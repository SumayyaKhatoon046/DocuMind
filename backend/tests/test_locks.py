"""Unit tests for the per-scope activity/exclusive gate. No files, network, or sleeps."""
import threading
import uuid

import pytest

from app.errors import AppError
from app.services.locks import ScopeGate


def _gate() -> ScopeGate:
    return ScopeGate(str(uuid.uuid4()))


def _code(exc: BaseException) -> str:
    return getattr(exc, "code", "")


def test_activity_leases_can_overlap_then_release():
    gate = _gate()
    gate.acquire_activity()
    gate.acquire_activity()  # the same thread may nest
    assert gate.reader_count == 1
    gate.release_activity()
    assert gate.reader_count == 1
    gate.release_activity()
    assert gate.reader_count == 0


def test_deletion_waits_for_activity_holders():
    gate = _gate()
    gate.acquire_activity()
    intent = gate.register_deletion_intent()

    assert gate.try_acquire_deletion(intent) is False
    assert gate.has_writer is False

    gate.release_activity()
    assert gate.try_acquire_deletion(intent) is True
    assert gate.has_writer is True
    gate.release_deletion()
    assert gate.has_writer is False


def test_writer_preference_blocks_new_activity_until_intent_leaves():
    gate = _gate()
    gate.acquire_activity()
    intent = gate.register_deletion_intent()

    started = threading.Event()
    acquired = threading.Event()

    def worker() -> None:
        started.set()
        gate.acquire_activity()
        acquired.set()
        gate.release_activity()

    thread = threading.Thread(target=worker)
    thread.start()
    assert started.wait(2)
    # A pending deletion blocks new readers even before it owns the barrier.
    assert acquired.wait(0.1) is False

    gate.abandon_deletion(intent)
    assert acquired.wait(2) is True
    thread.join(2)
    gate.release_activity()
    assert not thread.is_alive()


def test_fifo_tickets_acquire_in_order():
    gate = _gate()
    first = gate.register_deletion_intent()
    second = gate.register_deletion_intent()

    assert gate.try_acquire_deletion(second) is False
    assert gate.try_acquire_deletion(first) is True
    assert gate.try_acquire_deletion(second) is False
    gate.release_deletion()
    assert gate.try_acquire_deletion(second) is True
    gate.release_deletion()


def test_abandoning_the_head_promotes_the_next_ticket():
    gate = _gate()
    first = gate.register_deletion_intent()
    second = gate.register_deletion_intent()

    gate.abandon_deletion(first)
    assert gate.try_acquire_deletion(second) is True
    gate.release_deletion()


def test_reentrant_activity_does_not_deadlock_behind_a_waiting_deletion():
    gate = _gate()
    gate.acquire_activity()
    intent = gate.register_deletion_intent()

    # The same thread already holds a lease; it must be able to re-enter without waiting.
    gate.acquire_activity()
    gate.release_activity()
    gate.release_activity()

    assert gate.try_acquire_deletion(intent) is True
    gate.release_deletion()


def test_broken_scope_rejects_activity_and_deletion():
    gate = _gate()
    intent = gate.register_deletion_intent()
    gate.mark_broken()

    with pytest.raises(AppError) as activity_exc:
        gate.acquire_activity()
    assert _code(activity_exc.value) == "SCOPE_INCONSISTENT"

    with pytest.raises(AppError) as intent_exc:
        gate.register_deletion_intent()
    assert _code(intent_exc.value) == "SCOPE_INCONSISTENT"

    with pytest.raises(AppError) as acquire_exc:
        gate.try_acquire_deletion(intent)
    assert _code(acquire_exc.value) == "SCOPE_INCONSISTENT"


def test_release_without_acquisition_is_an_error():
    gate = _gate()
    with pytest.raises(RuntimeError):
        gate.release_activity()
    with pytest.raises(RuntimeError):
        gate.release_deletion()


def test_activity_depth_is_thread_owned():
    gate = _gate()
    gate.acquire_activity()
    result: list[BaseException] = []

    def worker() -> None:
        try:
            gate.release_activity()
        except BaseException as exc:  # noqa: BLE001 - the test inspects the exact failure
            result.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join(2)
    assert result and isinstance(result[0], RuntimeError)
    gate.release_activity()
    assert gate.reader_count == 0
