"""Per-session serialisation for document artifacts.

Two different locks are needed:

* ``session_lock`` is a re-entrant thread lock. It protects one session's files while a
  worker thread reads or writes them. The heavy work (PDF parsing, Gemini calls) runs in
  worker threads, so a normal thread lock is the right tool. It is owned by the thread
  that acquired it; never acquire it on one thread and release it on another.

* ``ScopeGate`` is the activity/exclusive gate. Artifact readers and writers take a shared
  activity lease; a document deletion takes the exclusive side for the whole operation.
  A deletion intent is queued FIFO, so one long-running delete cannot starve another, and
  new activity waits behind a pending deletion (writer preference). The gate itself is not
  thread-owned: its own condition variable protects the counters, so a deletion may poll
  from the event loop while activity holders are in worker threads.

Memory safety
-------------
Both registries are process-local (correct for the single worker Render runs). They are
now bounded so a client cannot grow them without limit by inventing session IDs:

* session locks are a fixed array of ``SESSION_LOCK_STRIPES`` RLocks selected by a stable
  hash of the session ID. Different sessions may share one stripe (slightly less
  concurrency, still correct); no per-session object is ever created.
* gates live in a reference-counted registry. A caller must ``acquire_scope_gate`` and
  pair it with ``release_scope_gate`` in a ``finally`` (or use ``scope_activity``). A gate
  is evicted only when it is provably idle: zero references, no readers, no writer and no
  waiting deletion. Broken gates are never evicted, because BROKEN must stay permanent
  until a restart. The registry is hard-capped at ``REGISTRY_CAP``; if the cap is reached
  and no gate can be safely evicted, the request fails closed with a 503 capacity error.
"""
import threading
import zlib
from collections import OrderedDict, deque
from contextlib import contextmanager

from app.errors import AppError

# A fixed number of RLocks. A client can create many session IDs, but never more locks.
SESSION_LOCK_STRIPES = 1024
_SESSION_LOCKS: tuple[threading.RLock, ...] = tuple(
    threading.RLock() for _ in range(SESSION_LOCK_STRIPES)
)

# The gate registry is per-session (its FIFO/queue state cannot be shared) but bounded.
REGISTRY_CAP = 4096

_guard = threading.Lock()
_gates: "OrderedDict[str, ScopeGate]" = OrderedDict()
_gate_refs: dict[str, int] = {}


def _stripe_index(session_id: str) -> int:
    """Stable stripe for a session ID. Deterministic across processes (CRC-32)."""
    return zlib.crc32(session_id.encode("utf-8")) % SESSION_LOCK_STRIPES


def session_lock(session_id: str) -> threading.RLock:
    """Return this session's fixed stripe lock. Never allocates a new lock."""
    return _SESSION_LOCKS[_stripe_index(session_id)]


def _registry_capacity() -> AppError:
    return AppError(
        503,
        "CAPACITY_EXCEEDED",
        "The server is busy right now. Please try again shortly.",
    )


def _evict_idle_lru_locked() -> bool:
    """Evict the oldest provably idle gate. Caller must hold ``_guard``."""
    for session_id in list(_gates.keys()):
        if _gate_refs.get(session_id, 0) > 0:
            continue
        gate = _gates.get(session_id)
        if gate is None:
            continue
        if gate.is_idle():
            _gates.pop(session_id, None)
            _gate_refs.pop(session_id, None)
            return True
    return False


def acquire_scope_gate(session_id: str) -> "ScopeGate":
    """Return the shared gate for a session and take one reference on it.

    Every call must be paired with ``release_scope_gate(session_id)`` once the caller can
    no longer touch the gate (including after cancelling a request whose worker thread
    still runs). Raises a 503 AppError when the registry is full of active gates.
    """
    with _guard:
        gate = _gates.get(session_id)
        if gate is None:
            if len(_gates) >= REGISTRY_CAP and not _evict_idle_lru_locked():
                raise _registry_capacity()
            gate = ScopeGate(session_id)
            _gates[session_id] = gate
            _gate_refs[session_id] = 0
        else:
            _gates.move_to_end(session_id)
        _gate_refs[session_id] = _gate_refs.get(session_id, 0) + 1
        return gate


def release_scope_gate(session_id: str) -> None:
    """Drop one reference. Evicts the gate only when it is completely idle."""
    with _guard:
        refs = _gate_refs.get(session_id)
        if refs is None or refs <= 0:
            raise RuntimeError("scope gate released without acquisition")
        refs -= 1
        if refs > 0:
            _gate_refs[session_id] = refs
            return
        _gate_refs[session_id] = 0
        gate = _gates.get(session_id)
        # A broken gate is permanent for the process: never replace it with a fresh one.
        if gate is not None and gate.is_idle():
            _gates.pop(session_id, None)
            _gate_refs.pop(session_id, None)


@contextmanager
def scope_activity(session_id: str):
    """Hold one gate reference plus a shared activity lease for the block."""
    gate = acquire_scope_gate(session_id)
    try:
        with gate.activity():
            yield gate
    finally:
        release_scope_gate(session_id)


def get_scope_gate(session_id: str) -> "ScopeGate":
    """Return the shared gate without taking a reference.

    Kept for inspection/tests. Production code must use ``acquire_scope_gate`` (or
    ``scope_activity``) so the gate cannot be evicted while it is in use.
    """
    with _guard:
        gate = _gates.get(session_id)
        if gate is None:
            gate = ScopeGate(session_id)
            _gates[session_id] = gate
            _gate_refs.setdefault(session_id, 0)
        else:
            _gates.move_to_end(session_id)
        return gate


def registry_size() -> int:
    with _guard:
        return len(_gates)


def refcount(session_id: str) -> int:
    with _guard:
        return _gate_refs.get(session_id, 0)


def reset_lock_state() -> None:
    """Test-only: forget every gate. Never call while a request is in flight."""
    with _guard:
        _gates.clear()
        _gate_refs.clear()


def _scope_inconsistent() -> AppError:
    return AppError(
        503,
        "SCOPE_INCONSISTENT",
        "This session's documents are being repaired. Restart the server or contact support.",
    )


class DeletionIntent:
    """One queued deletion. The ticket fixes its place in the FIFO queue."""

    __slots__ = ("scope", "ticket")

    def __init__(self, scope: str, ticket: int) -> None:
        self.scope = scope
        self.ticket = ticket


class ScopeGate:
    """Shared activity leases plus one exclusive deletion barrier per session."""

    def __init__(self, scope: str) -> None:
        self.scope = scope
        self._cond = threading.Condition(threading.Lock())
        self._readers = 0
        self._writer = False
        self._waiting: deque[DeletionIntent] = deque()
        self._next_ticket = 0
        self._broken = False
        self._local = threading.local()

    # ------------------------------------------------------------------ activity
    def acquire_activity(self) -> None:
        """Take a shared lease. Re-entrant for the same thread.

        The re-entrant check happens before the condition lock so a thread that already
        holds a lease never blocks on its own gate while a deletion is waiting.
        """
        depth = getattr(self._local, "depth", 0)
        if depth:
            # A thread that already holds a lease must not block on its own gate, but a
            # BROKEN scope must not hand out another lease either. Check without waiting;
            # the existing lease can still be released normally.
            with self._cond:
                if self._broken:
                    raise _scope_inconsistent()
            self._local.depth = depth + 1
            return

        with self._cond:
            while True:
                if self._broken:
                    raise _scope_inconsistent()
                if not self._writer and not self._waiting:
                    self._readers += 1
                    self._local.depth = 1
                    return
                self._cond.wait()

    def release_activity(self) -> None:
        depth = getattr(self._local, "depth", 0)
        if depth <= 0:
            raise RuntimeError("activity lease released without acquisition")
        depth -= 1
        self._local.depth = depth
        if depth == 0:
            with self._cond:
                self._readers -= 1
                if self._readers < 0:
                    self._readers = 0
                    raise RuntimeError("activity lease accounting underflow")
                self._cond.notify_all()

    @contextmanager
    def activity(self):
        self.acquire_activity()
        try:
            yield self
        finally:
            self.release_activity()

    # ------------------------------------------------------------------ deletion
    def register_deletion_intent(self) -> DeletionIntent:
        with self._cond:
            if self._broken:
                raise _scope_inconsistent()
            intent = DeletionIntent(self.scope, self._next_ticket)
            self._next_ticket += 1
            self._waiting.append(intent)
            return intent

    def try_acquire_deletion(self, intent: DeletionIntent) -> bool:
        """Non-blocking. Called from the event loop, so it must never wait."""
        with self._cond:
            if self._broken:
                raise _scope_inconsistent()
            if self._writer:
                return False
            if not self._waiting or self._waiting[0] is not intent:
                return False
            if self._readers != 0:
                return False
            self._waiting.popleft()
            self._writer = True
            return True

    def abandon_deletion(self, intent: DeletionIntent) -> None:
        """Remove a timed-out or cancelled intent. Safe if the gate was marked broken."""
        with self._cond:
            try:
                self._waiting.remove(intent)
            except ValueError:
                return
            self._cond.notify_all()

    def release_deletion(self) -> None:
        with self._cond:
            if not self._writer:
                raise RuntimeError("deletion barrier released without acquisition")
            self._writer = False
            self._cond.notify_all()

    def mark_broken(self) -> None:
        """Fail closed: no new activity and no new deletion for this scope."""
        with self._cond:
            self._broken = True
            self._waiting.clear()
            self._cond.notify_all()

    def is_broken(self) -> bool:
        with self._cond:
            return self._broken

    def should_cancel(self) -> bool:
        """True when a deletion is waiting or the scope is broken (advisory)."""
        with self._cond:
            return self._broken or bool(self._waiting)

    def is_idle(self) -> bool:
        """True only when no caller can be using or waiting on this gate.

        A broken gate is never idle: BROKEN is permanent for the process and must not be
        silently replaced by a fresh gate.
        """
        with self._cond:
            return (
                not self._broken
                and self._readers == 0
                and not self._writer
                and not self._waiting
            )

    # ------------------------------------------------------------------ inspection
    @property
    def reader_count(self) -> int:
        with self._cond:
            return self._readers

    @property
    def has_writer(self) -> bool:
        with self._cond:
            return self._writer

    @property
    def waiting_count(self) -> int:
        with self._cond:
            return len(self._waiting)
