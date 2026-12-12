"""Task 7: bounded lock stripes and the reference-counted, idle-only-evicting gate registry."""
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.errors import AppError
from app.services import locks


@pytest.fixture(autouse=True)
def _clean_registry():
    locks.reset_lock_state()
    yield
    locks.reset_lock_state()


# ------------------------------------------------------------------ fixed lock stripes
def test_exactly_1024_striped_rlocks():
    assert locks.SESSION_LOCK_STRIPES == 1024
    assert len(locks._SESSION_LOCKS) == 1024


def test_session_to_stripe_mapping_is_stable_and_bounded():
    session_id = str(uuid.uuid4())
    stripe = locks._stripe_index(session_id)
    assert 0 <= stripe < locks.SESSION_LOCK_STRIPES
    assert locks._stripe_index(session_id) == stripe
    assert locks.session_lock(session_id) is locks._SESSION_LOCKS[stripe]


def test_many_session_ids_never_grow_the_lock_array():
    before = len(locks._SESSION_LOCKS)
    for _ in range(5000):
        locks.session_lock(str(uuid.uuid4()))
    assert len(locks._SESSION_LOCKS) == before == 1024


# ------------------------------------------------------------------ registry boundaries
def test_gate_registry_never_exceeds_its_cap(monkeypatch):
    monkeypatch.setattr(locks, "REGISTRY_CAP", 4)
    held = []
    try:
        for _ in range(4):
            session_id = str(uuid.uuid4())
            held.append((session_id, locks.acquire_scope_gate(session_id)))
        assert locks.registry_size() == 4

        with pytest.raises(AppError) as exc:
            locks.acquire_scope_gate(str(uuid.uuid4()))
        assert exc.value.status_code == 503
        assert exc.value.code == "CAPACITY_EXCEEDED"
        assert locks.registry_size() == 4
    finally:
        for session_id, _gate in held:
            locks.release_scope_gate(session_id)


def test_idle_least_recently_used_gate_is_evicted(monkeypatch):
    monkeypatch.setattr(locks, "REGISTRY_CAP", 2)
    first = locks.get_scope_gate("s1")
    second = locks.get_scope_gate("s2")
    assert locks.registry_size() == 2

    acquired = locks.acquire_scope_gate("s3")
    try:
        assert locks.registry_size() == 2
        assert locks.get_scope_gate("s1") is not first  # the oldest idle gate was replaced
        assert locks.get_scope_gate("s2") is second
    finally:
        locks.release_scope_gate("s3")


def test_active_gate_is_never_evicted(monkeypatch):
    monkeypatch.setattr(locks, "REGISTRY_CAP", 2)
    active = locks.acquire_scope_gate("active")
    locks.get_scope_gate("idle")
    assert locks.registry_size() == 2

    other = locks.acquire_scope_gate("other")  # must evict the idle gate, not the active one
    try:
        assert locks.get_scope_gate("active") is active
        assert locks.refcount("active") == 1
    finally:
        locks.release_scope_gate("other")
        locks.release_scope_gate("active")


def test_waiting_gate_is_never_evicted(monkeypatch):
    monkeypatch.setattr(locks, "REGISTRY_CAP", 2)
    gate = locks.acquire_scope_gate("waiting")
    intent = gate.register_deletion_intent()
    locks.release_scope_gate("waiting")  # zero references, but a queued deletion keeps it
    locks.get_scope_gate("idle")
    assert locks.registry_size() == 2

    other = locks.acquire_scope_gate("other")
    try:
        assert locks.get_scope_gate("waiting") is gate
        assert gate.waiting_count == 1
    finally:
        locks.release_scope_gate("other")
        gate.abandon_deletion(intent)


def test_broken_gate_is_never_evicted(monkeypatch):
    monkeypatch.setattr(locks, "REGISTRY_CAP", 2)
    gate = locks.acquire_scope_gate("broken")
    gate.mark_broken()
    locks.release_scope_gate("broken")  # zero references, still permanent
    locks.get_scope_gate("idle")
    assert locks.registry_size() == 2

    other = locks.acquire_scope_gate("other")
    try:
        assert locks.get_scope_gate("broken") is gate
        assert gate.is_broken() is True
    finally:
        locks.release_scope_gate("other")


def test_only_broken_gates_left_produces_the_capacity_error(monkeypatch):
    monkeypatch.setattr(locks, "REGISTRY_CAP", 2)
    for session_id in ("b1", "b2"):
        gate = locks.acquire_scope_gate(session_id)
        gate.mark_broken()
        locks.release_scope_gate(session_id)
    assert locks.registry_size() == 2

    with pytest.raises(AppError) as exc:
        locks.acquire_scope_gate("b3")
    assert exc.value.status_code == 503
    assert exc.value.code == "CAPACITY_EXCEEDED"
    assert locks.registry_size() == 2


# ------------------------------------------------------------------ sharing and reference counts
def test_one_session_never_gets_two_independent_gates():
    first = locks.acquire_scope_gate("shared")
    second = locks.acquire_scope_gate("shared")
    assert first is second
    assert locks.refcount("shared") == 2

    locks.release_scope_gate("shared")
    assert locks.refcount("shared") == 1
    locks.release_scope_gate("shared")
    assert locks.refcount("shared") == 0
    assert locks.registry_size() == 0


def test_exceptions_release_the_gate_reference():
    with pytest.raises(RuntimeError):
        with locks.scope_activity("exception"):
            assert locks.refcount("exception") == 1
            raise RuntimeError("boom")

    assert locks.refcount("exception") == 0
    assert locks.registry_size() == 0


def test_release_without_acquisition_is_rejected():
    with pytest.raises(RuntimeError):
        locks.release_scope_gate("never-acquired")


# ------------------------------------------------------------------ API boundary mapping
def test_api_maps_capacity_exhaustion_to_a_safe_503(make_api, new_session, monkeypatch):
    client = make_api()
    _, headers = new_session()
    monkeypatch.setattr(locks, "REGISTRY_CAP", 0)

    response = client.get("/documents", headers=headers)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "CAPACITY_EXCEEDED"
    assert response.json()["error"]["message"]


# ------------------------------------------------------------------ bounded stress
def test_bounded_concurrent_activity_never_deadlocks():
    sessions = [f"stress-{index}" for index in range(128)]
    barrier = threading.Barrier(16)

    def worker(offset):
        barrier.wait(timeout=5)
        for step in range(20):
            with locks.scope_activity(sessions[(offset + step) % len(sessions)]):
                pass
        return True

    with ThreadPoolExecutor(max_workers=16) as pool:
        futures = [pool.submit(worker, index) for index in range(16)]
        results = [future.result(timeout=10) for future in futures]

    assert all(results)
    assert locks.registry_size() == 0
