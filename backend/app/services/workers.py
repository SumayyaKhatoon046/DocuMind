"""Lifecycle tracking for executor-thread workers and background jobs.

Why this exists
---------------
``asyncio.to_thread`` returns an asyncio future, but cancelling that future does not stop
the thread. Without an explicit record, a cancelled request can release a lock or restore
artifacts while the thread is still mutating them, and shutdown can exit with work in
flight.

This module keeps a process-local, per-event-loop registry:
  * every tracked thread is registered BEFORE it is submitted;
  * the registry keeps the real ``concurrent.futures.Future`` completion signal;
  * a record is removed only when that thread has genuinely finished;
  * cancelled awaiters can wait for the real completion (repeated cancellation safe);
  * shutdown can stop accepting new work and drain the active set with a bound.
"""
import asyncio
import concurrent.futures
import contextvars
import logging
import threading
import time
import uuid
import weakref
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from app.errors import AppError

logger = logging.getLogger("documind")


def _shutting_down() -> AppError:
    return AppError(
        503,
        "SERVER_SHUTTING_DOWN",
        "The server is shutting down. Please try again later.",
    )


@dataclass(frozen=True)
class WorkerContext:
    """Metadata that associates a worker with an operation (never file contents)."""

    session_id: str | None = None
    document_id: str | None = None


@dataclass
class WorkerRecord:
    worker_id: str
    kind: str
    context: WorkerContext
    started_at: float
    state: str = "running"
    completion: concurrent.futures.Future | None = None
    # Exactly ONE asyncio wrapper per completion signal. It carries a done callback that
    # retrieves the exception so a cancelled awaiter can never leave an abandoned future
    # to log "Future exception was never retrieved" when the worker later fails.
    async_completion: asyncio.Future | None = None
    task: asyncio.Task | None = None


@dataclass
class WorkerHandle:
    """Handle to one tracked thread worker.

    ``completion`` is the authoritative signal and is retained by both the handle and
    the registry. Awaiting through ``asyncio.shield`` means cancelling the awaiter can
    never cancel the underlying concurrent future.
    """

    record: WorkerRecord
    registry: "WorkerRegistry"

    @property
    def worker_id(self) -> str:
        return self.record.worker_id

    @property
    def kind(self) -> str:
        return self.record.kind

    @property
    def done(self) -> bool:
        completion = self.record.completion
        return completion is not None and completion.done()

    async def wait(self) -> Any:
        """Await the real thread result. Cancelling this await does not cancel the thread."""
        completion = self.record.completion
        if completion is None:  # pragma: no cover - only job records have no completion
            raise RuntimeError("this worker has no thread completion signal")
        return await asyncio.shield(self._async_completion(completion))

    def _async_completion(self, completion: concurrent.futures.Future) -> asyncio.Future:
        """Return the single shared asyncio wrapper for this completion signal.

        Reusing one wrapper (instead of wrapping on every await) is what makes the
        cancellation path safe: its done callback always retrieves a late exception, so
        cancelling ``wait()`` cannot abandon a future that later fails.
        """
        waiter = self.record.async_completion
        if waiter is None:
            waiter = asyncio.wrap_future(completion)
            waiter.add_done_callback(_consume_async_result)
            self.record.async_completion = waiter
        return waiter

    async def wait_for_completion(self, *, suppress_errors: bool = False) -> None:
        """Wait until the underlying thread has actually finished.

        Safe under repeated cancellation: each CancelledError is consumed with
        ``Task.uncancel()`` and the wait resumes. The thread is never claimed stopped.
        """
        completion = self.record.completion
        if completion is None:  # pragma: no cover - only job records have no completion
            return
        waiter = self._async_completion(completion)
        while not completion.done():
            try:
                await asyncio.shield(waiter)
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if task is not None:
                    task.uncancel()
                continue
            except BaseException:
                if not suppress_errors:
                    raise
                return
        if completion.cancelled():
            return
        if suppress_errors:
            try:
                completion.result()
            except BaseException:
                return
            return
        completion.result()


class WorkerRegistry:
    """Thread-safe active-worker set for one event loop."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: dict[str, WorkerRecord] = {}
        self._accepting = True

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        """Genuine application startup. This is the only place draining is reset."""
        with self._lock:
            self._accepting = True

    @property
    def accepting(self) -> bool:
        with self._lock:
            return self._accepting

    def begin_shutdown(self) -> None:
        with self._lock:
            self._accepting = False

    # ------------------------------------------------------------------ inspection
    def active_count(self) -> int:
        with self._lock:
            return len(self._active)

    def active_workers(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            records = list(self._active.values())
        return [
            {
                "worker_id": record.worker_id,
                "kind": record.kind,
                "session_id": record.context.session_id,
                "document_id": record.context.document_id,
                "state": record.state,
                "age_seconds": round(now - record.started_at, 3),
            }
            for record in records
        ]

    # ------------------------------------------------------------------ registration
    def _register(self, kind: str, context: WorkerContext) -> WorkerRecord:
        with self._lock:
            if not self._accepting:
                raise _shutting_down()
            record = WorkerRecord(
                worker_id=str(uuid.uuid4()),
                kind=kind,
                context=context,
                started_at=time.monotonic(),
            )
            self._active[record.worker_id] = record
            return record

    def register_thread(
        self,
        kind: str,
        context: WorkerContext,
        completion: concurrent.futures.Future,
    ) -> WorkerHandle:
        record = self._register(kind, context)
        record.completion = completion
        return WorkerHandle(record=record, registry=self)

    def thread_finished(
        self, worker_id: str, completion: concurrent.futures.Future
    ) -> None:
        """Completion callback, executed in the worker thread."""
        exc: BaseException | None = None
        if not completion.cancelled():
            try:
                exc = completion.exception()
            except BaseException as error:  # pragma: no cover - defensive
                exc = error
        with self._lock:
            record = self._active.pop(worker_id, None)
        if record is not None and exc is not None:
            logger.error(
                "WORKER_FAILED kind=%s session=%s document=%s",
                record.kind,
                record.context.session_id,
                record.context.document_id,
                exc_info=exc,
            )

    def discard(self, worker_id: str) -> None:
        """Remove a record whose submission failed before any thread started."""
        with self._lock:
            self._active.pop(worker_id, None)

    @asynccontextmanager
    async def track_job(
        self, kind: str, context: WorkerContext
    ) -> AsyncIterator[WorkerRecord]:
        """Track the current background job until its ``finally`` runs."""
        record = self._register(kind, context)
        record.task = asyncio.current_task()
        try:
            yield record
        finally:
            with self._lock:
                self._active.pop(record.worker_id, None)

    # ------------------------------------------------------------------ draining
    async def drain(self, timeout_seconds: float) -> bool:
        """Wait for the active set to empty. Never cancels or completes workers itself."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds
        while True:
            with self._lock:
                active = list(self._active.values())
            if not active:
                return True
            if loop.time() >= deadline:
                logger.error(
                    "WORKER_DRAIN_TIMEOUT active=%s", self.active_workers()
                )
                return False
            await asyncio.sleep(0.02)


# One registry per event loop. A new application loop (or a new asyncio.run in tests)
# starts fresh; a drained registry is never reset in place after shutdown.
_registries: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, WorkerRegistry]" = (
    weakref.WeakKeyDictionary()
)
_registries_lock = threading.Lock()


def get_worker_registry() -> WorkerRegistry:
    loop = asyncio.get_running_loop()
    with _registries_lock:
        registry = _registries.get(loop)
        if registry is None:
            registry = WorkerRegistry()
            _registries[loop] = registry
        return registry


def _consume_async_result(future: asyncio.Future) -> None:
    """Prevent 'exception was never retrieved' on the scheduling future."""
    if future.cancelled():
        return
    try:
        future.exception()
    except BaseException:  # pragma: no cover - defensive
        return


def start_tracked_thread(
    kind: str,
    fn: Callable[..., Any],
    *args: Any,
    context: WorkerContext | None = None,
    **kwargs: Any,
) -> WorkerHandle:
    """Submit ``fn`` to the loop's default executor and track the real thread."""
    registry = get_worker_registry()
    loop = asyncio.get_running_loop()
    worker_context = context or WorkerContext()
    completion: concurrent.futures.Future = concurrent.futures.Future()
    copied = contextvars.copy_context()

    def call() -> Any:
        try:
            result = copied.run(fn, *args, **kwargs)
        except BaseException as exc:
            completion.set_exception(exc)
            raise
        else:
            completion.set_result(result)
            return result

    handle = registry.register_thread(kind, worker_context, completion)
    completion.add_done_callback(
        lambda future: registry.thread_finished(handle.worker_id, future)
    )
    try:
        scheduling = loop.run_in_executor(None, call)
    except BaseException:
        registry.discard(handle.worker_id)
        raise
    scheduling.add_done_callback(_consume_async_result)
    return handle


async def run_tracked_thread(
    kind: str,
    fn: Callable[..., Any],
    *args: Any,
    context: WorkerContext | None = None,
    **kwargs: Any,
) -> Any:
    """Tracked replacement for ``await asyncio.to_thread(...)``."""
    handle = start_tracked_thread(kind, fn, *args, context=context, **kwargs)
    return await handle.wait()
