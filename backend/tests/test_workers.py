"""Focused tests for Group C: worker tracking, C2 cancellation safety and shutdown drain."""
import asyncio
import threading
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.config import get_settings
from app.errors import AppError
from app.schemas import DocumentOut, DocumentStatus
from app.services import documents as document_service
from app.services.deletion import delete_owned_document
from app.services.document_repo import DocumentRecord, MemoryDocumentRepository
from app.services.documents import _load_fresh, _save_registry
from app.services.locks import get_scope_gate, refcount
from app.services.paths import registry_path, upload_path
from app.services.workers import (
    WorkerContext,
    get_worker_registry,
    run_tracked_thread,
    start_tracked_thread,
)
from app.storage.artifacts import LocalArtifactStore
from app.storage.keys import object_key

USER = str(uuid.uuid4())


async def _wait_until(predicate, timeout=5.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not reached in time")
        await asyncio.sleep(0.01)


def test_tracked_thread_registers_and_releases_on_success():
    async def scenario():
        registry = get_worker_registry()
        started, release = threading.Event(), threading.Event()

        def work():
            started.set()
            assert release.wait(5)
            return 42

        task = asyncio.create_task(
            run_tracked_thread(
                "test-worker",
                work,
                context=WorkerContext(session_id="session-1", document_id="doc-1"),
            )
        )
        await _wait_until(started.is_set)
        assert registry.active_count() == 1
        info = registry.active_workers()[0]
        assert info["kind"] == "test-worker"
        assert info["session_id"] == "session-1"
        assert info["document_id"] == "doc-1"

        release.set()
        assert await task == 42
        await _wait_until(lambda: registry.active_count() == 0)

    asyncio.run(scenario())


def test_tracked_thread_registers_and_releases_on_failure():
    async def scenario():
        registry = get_worker_registry()

        def work():
            raise ValueError("worker exploded")

        with pytest.raises(ValueError):
            await run_tracked_thread("test-worker", work)
        await _wait_until(lambda: registry.active_count() == 0)

    asyncio.run(scenario())


def test_cancelled_await_keeps_worker_tracked_until_thread_finishes():
    async def scenario():
        registry = get_worker_registry()
        started, release = threading.Event(), threading.Event()

        def work():
            started.set()
            assert release.wait(5)
            return "done"

        handle = start_tracked_thread("test-worker", work)
        waiter = asyncio.create_task(handle.wait())
        await _wait_until(started.is_set)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter

        # The awaiting coroutine is gone, but the thread still runs.
        assert registry.active_count() == 1
        release.set()
        await handle.wait_for_completion()
        await _wait_until(lambda: registry.active_count() == 0)

    asyncio.run(scenario())


def test_repeated_cancellation_still_waits_for_the_real_thread():
    async def scenario():
        registry = get_worker_registry()
        started, release = threading.Event(), threading.Event()

        def work():
            started.set()
            assert release.wait(5)
            return "done"

        handle = start_tracked_thread("test-worker", work)
        waiter = asyncio.create_task(handle.wait())
        await _wait_until(started.is_set)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter

        completion_waiter = asyncio.create_task(handle.wait_for_completion())
        await asyncio.sleep(0.05)
        completion_waiter.cancel()
        await asyncio.sleep(0.05)
        assert completion_waiter.done() is False
        assert registry.active_count() == 1

        release.set()
        await asyncio.wait_for(completion_waiter, 5)
        await _wait_until(lambda: registry.active_count() == 0)

    asyncio.run(scenario())


def test_drain_waits_for_active_workers():
    async def scenario():
        registry = get_worker_registry()
        started, release = threading.Event(), threading.Event()

        def work():
            started.set()
            assert release.wait(5)

        start_tracked_thread("test-worker", work)
        await _wait_until(started.is_set)
        registry.begin_shutdown()
        drain = asyncio.create_task(registry.drain(5))
        await asyncio.sleep(0.05)
        assert drain.done() is False

        release.set()
        assert await drain is True
        await _wait_until(lambda: registry.active_count() == 0)

    asyncio.run(scenario())


def test_drain_timeout_keeps_records_and_non_accepting_state():
    async def scenario():
        registry = get_worker_registry()
        started, release = threading.Event(), threading.Event()

        def work():
            started.set()
            assert release.wait(5)

        start_tracked_thread("test-worker", work)
        await _wait_until(started.is_set)
        registry.begin_shutdown()

        assert await registry.drain(0.05) is False
        assert registry.accepting is False
        assert registry.active_count() == 1

        release.set()
        assert await registry.drain(5) is True
        assert registry.accepting is False  # only a new application startup resets this

    asyncio.run(scenario())


def test_shutdown_rejects_new_thread_and_job_work():
    async def scenario():
        registry = get_worker_registry()
        registry.begin_shutdown()

        with pytest.raises(AppError) as thread_exc:
            start_tracked_thread("test-worker", lambda: None)
        assert thread_exc.value.code == "SERVER_SHUTTING_DOWN"

        with pytest.raises(AppError) as job_exc:
            async with registry.track_job("test-job", WorkerContext()):
                pass
        assert job_exc.value.code == "SERVER_SHUTTING_DOWN"

    asyncio.run(scenario())


def test_job_tracking_releases_on_success_exception_and_cancellation():
    async def scenario():
        registry = get_worker_registry()

        async with registry.track_job("test-job", WorkerContext(session_id="s")):
            assert registry.active_count() == 1
        assert registry.active_count() == 0

        with pytest.raises(RuntimeError):
            async with registry.track_job("test-job", WorkerContext()):
                raise RuntimeError("job exploded")
        assert registry.active_count() == 0

        entered, release = asyncio.Event(), asyncio.Event()

        async def cancellable_job():
            async with registry.track_job("test-job", WorkerContext()):
                entered.set()
                await release.wait()

        task = asyncio.create_task(cancellable_job())
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert registry.active_count() == 0

    asyncio.run(scenario())


def _local_document(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("INDEX_SIGNING_KEY", "k" * 48)
    get_settings.cache_clear()
    session_id, document_id = str(uuid.uuid4()), str(uuid.uuid4())
    _save_registry(
        session_id,
        [
            DocumentOut(
                document_id=document_id,
                filename="a.pdf",
                file_type="pdf",
                size_bytes=9,
                status=DocumentStatus.READY,
                created_at="2026-01-01T00:00:00+00:00",
                updated_at="2026-01-01T00:00:00+00:00",
            )
        ],
    )
    upload = upload_path(session_id, document_id, "pdf")
    upload.parent.mkdir(parents=True, exist_ok=True)
    upload.write_bytes(b"%PDF-fake")
    repo = MemoryDocumentRepository()
    repo.seed(
        DocumentRecord(
            document_id=document_id,
            session_id=session_id,
            user_id=USER,
            filename="a.pdf",
            file_type="pdf",
            size_bytes=9,
            object_key=object_key(USER, document_id, "upload.pdf"),
            status="ready",
            created_at="2026-01-01T00:00:00+00:00",
        )
    )
    return session_id, document_id, repo, LocalArtifactStore()


def test_deletion_barrier_held_until_cancelled_artifact_worker_finishes(
    tmp_path, monkeypatch
):
    session_id, document_id, repo, store = _local_document(tmp_path, monkeypatch)
    entered, release = threading.Event(), threading.Event()
    original = document_service.delete_document

    def blocking_delete(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(document_service, "delete_document", blocking_delete)

    async def scenario():
        registry = get_worker_registry()
        gate = get_scope_gate(session_id)
        task = asyncio.create_task(
            delete_owned_document(session_id, document_id, USER, repo, store)
        )
        await _wait_until(entered.is_set)
        assert gate.has_writer is True

        task.cancel()
        await asyncio.sleep(0.05)
        task.cancel()  # second cancellation during the completion wait
        await asyncio.sleep(0.05)

        # The thread is still blocked, so the barrier must still be held.
        assert gate.has_writer is True
        assert registry.active_count() == 1
        assert task.done() is False

        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)

        await _wait_until(lambda: registry.active_count() == 0)
        assert gate.has_writer is False
        assert gate.is_broken() is False
        # Compensation ran only after the thread finished.
        assert _load_fresh(session_id)[0].document_id == document_id
        assert upload_path(session_id, document_id, "pdf").exists()
        assert await repo.get(session_id, document_id, USER) is not None

    asyncio.run(scenario())


def test_shutdown_skipped_processing_is_recovered_as_failed(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("INDEX_SIGNING_KEY", "k" * 48)
    get_settings.cache_clear()
    session_id, document_id = str(uuid.uuid4()), str(uuid.uuid4())
    old = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat(timespec="seconds")
    _save_registry(
        session_id,
        [
            DocumentOut(
                document_id=document_id,
                filename="a.pdf",
                file_type="pdf",
                size_bytes=9,
                status=DocumentStatus.PROCESSING,
                created_at=old,
                updated_at=old,
            )
        ],
    )

    async def scenario():
        registry = get_worker_registry()
        registry.begin_shutdown()
        await document_service.process_document(session_id, document_id)
        assert registry.active_count() == 0

    asyncio.run(scenario())

    docs = _load_fresh(session_id)
    assert docs[0].status == DocumentStatus.FAILED
    assert docs[0].error_code == "PROCESSING_INTERRUPTED"
    assert registry_path(session_id).exists()


# ------------------------------------------------------ Task 11: completion wrapper contract
def test_one_shared_asyncio_wrapper_per_completion_signal():
    async def scenario():
        release = threading.Event()

        def work():
            assert release.wait(5)
            return 1

        handle = start_tracked_thread("test-worker", work)
        completion = handle.record.completion
        first = handle._async_completion(completion)
        second = handle._async_completion(completion)
        assert first is second
        assert handle.record.async_completion is first

        release.set()
        assert await handle.wait() == 1
        assert handle._async_completion(completion) is first

    asyncio.run(scenario())


def test_worker_exception_propagates_to_the_awaiter():
    async def scenario():
        def work():
            raise ValueError("worker exploded")

        handle = start_tracked_thread("test-worker", work)
        with pytest.raises(ValueError, match="worker exploded"):
            await handle.wait()

    asyncio.run(scenario())


def test_cancelled_wait_then_late_worker_error_is_not_an_unretrieved_future():
    async def scenario():
        loop = asyncio.get_running_loop()
        contexts: list[dict] = []
        previous = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, context: contexts.append(context))
        try:
            started, release = threading.Event(), threading.Event()

            def work():
                started.set()
                assert release.wait(5)
                raise ValueError("late worker failure")

            handle = start_tracked_thread("test-worker", work)
            waiter = asyncio.create_task(handle.wait())
            await _wait_until(started.is_set)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter

            release.set()
            await _wait_until(lambda: handle.done)
            await _wait_until(lambda: get_worker_registry().active_count() == 0)
            # Let the loop run the wrapper's done callback before inspecting the handler.
            await asyncio.sleep(0.05)

            messages = [str(context.get("message", "")) for context in contexts]
            assert not any("never retrieved" in message.lower() for message in messages), messages
        finally:
            loop.set_exception_handler(previous)

    asyncio.run(scenario())


def test_wait_for_completion_suppresses_or_propagates_worker_error():
    async def scenario():
        def boom():
            raise RuntimeError("boom")

        suppressed = start_tracked_thread("test-worker", boom)
        await suppressed.wait_for_completion(suppress_errors=True)

        raised = start_tracked_thread("test-worker", boom)
        with pytest.raises(RuntimeError, match="boom"):
            await raised.wait_for_completion(suppress_errors=False)

    asyncio.run(scenario())


def test_repeated_cancellation_leaves_no_tracking_entry_after_completion():
    async def scenario():
        registry = get_worker_registry()
        started, release = threading.Event(), threading.Event()

        def work():
            started.set()
            assert release.wait(5)
            return "done"

        handle = start_tracked_thread("test-worker", work)
        waiter = asyncio.create_task(handle.wait())
        await _wait_until(started.is_set)
        for _ in range(3):
            waiter.cancel()
            await asyncio.sleep(0.01)
        with pytest.raises(asyncio.CancelledError):
            await waiter

        release.set()
        await handle.wait_for_completion()
        await _wait_until(lambda: registry.active_count() == 0)
        assert registry.active_workers() == []
        assert await registry.drain(1) is True

    asyncio.run(scenario())


def test_registry_still_tracks_until_real_worker_completion_then_drains():
    async def scenario():
        registry = get_worker_registry()
        entered, release = threading.Event(), threading.Event()

        def work():
            entered.set()
            assert release.wait(5)

        handle = start_tracked_thread("test-worker", work)
        await _wait_until(entered.is_set)

        assert registry.active_count() == 1
        assert await registry.drain(0.05) is False

        release.set()
        await handle.wait_for_completion()
        assert await registry.drain(5) is True
        assert registry.active_count() == 0

    asyncio.run(scenario())


def test_worker_backed_deletion_retains_gate_reference_until_completion(
    tmp_path, monkeypatch
):
    session_id, document_id, repo, store = _local_document(tmp_path, monkeypatch)
    entered, release = threading.Event(), threading.Event()
    original = document_service.delete_document

    def blocking_delete(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(document_service, "delete_document", blocking_delete)

    async def scenario():
        task = asyncio.create_task(
            delete_owned_document(session_id, document_id, USER, repo, store)
        )
        await _wait_until(entered.is_set)
        assert refcount(session_id) == 1

        task.cancel()
        await asyncio.sleep(0.05)
        # The request is cancelled, but the worker still runs and the gate must stay referenced.
        assert refcount(session_id) == 1

        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)

        await _wait_until(lambda: refcount(session_id) == 0)

    asyncio.run(scenario())
