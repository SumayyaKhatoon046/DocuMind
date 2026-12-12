"""Group D: full deletion regression and fault-injection matrix.

Existing coverage (not duplicated here):
  * preflight failures, snapshot failures, partial mutations, compensation read-back:
    tests/test_storage.py
  * registry/vector verification units and pre/post-DB verify failures:
    tests/test_deletion_verification.py
  * worker tracking, repeated cancellation of the artifact worker, drain/shutdown:
    tests/test_workers.py
  * DB cancellation (single), lost response after commit, confirmation failure,
    delete returning None: tests/test_storage.py
  * barrier wait/timeout and chat-vs-deletion races: tests/test_documents_api.py,
    tests/test_chat_concurrency.py, tests/test_locks.py

Added here (the gaps):
  [A] cancel during the artifact worker, then the worker raises  -> verified compensation
  [B] cancel during the artifact worker, compensation fails      -> 503 BROKEN, no success
  [C] repeated cancellation while the shielded DB delete runs    -> BROKEN, no restore
  [D] post-DB verification failure on the "delete returned None" -> 503, never 404/200
  [E] shutdown drain interacts with a blocked deletion worker    -> barrier held, then drained
  [F] restore_deletion is never called after the first DB attempt, across
      cancellation, ambiguous outcome, repeated cancellation and post-DB verify failure
  [G] recorder sanity: pre-DB failure DOES compensate
"""
import asyncio
import threading
import uuid

import pytest

from app.config import get_settings
from app.errors import AppError
from app.rag import vector_store
from app.schemas import DocumentOut, DocumentStatus
from app.services import documents as document_service
from app.services.deletion import delete_owned_document
from app.services.document_repo import DocumentRecord, MemoryDocumentRepository
from app.services.documents import _save_registry
from app.services.locks import get_scope_gate
from app.services.paths import upload_path
from app.services.workers import get_worker_registry
from app.storage.artifacts import LocalArtifactStore
from app.storage.keys import object_key

USER = str(uuid.uuid4())


@pytest.fixture(autouse=True)
def _settings(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("INDEX_SIGNING_KEY", "k" * 48)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def _wait_until(predicate, timeout=5.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not reached in time")
        await asyncio.sleep(0.01)


class RecordingRepository:
    """Marks the exact moment the first DB deletion attempt starts."""

    def __init__(self, inner):
        self.inner = inner
        self.db_attempted = False

    async def delete(self, *args, **kwargs):
        self.db_attempted = True
        return await self.inner.delete(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self.inner, name)


class RecordingStore:
    """Records restore_deletion calls together with the DB-attempt flag at that moment."""

    def __init__(self, inner, repo):
        self.inner = inner
        self.repo = repo
        self.restores: list[bool] = []

    def restore_deletion(self, *args, **kwargs):
        self.restores.append(self.repo.db_attempted)
        return self.inner.restore_deletion(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self.inner, name)


def _session():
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


def _recording_session():
    session_id, document_id, repo, store = _session()
    recording_repo = RecordingRepository(repo)
    recording_store = RecordingStore(store, recording_repo)
    return session_id, document_id, recording_repo, recording_store


# --------------------------------------------------------------------------- [A] / [B]
def test_cancel_then_worker_error_still_compensates_and_keeps_gate_usable(monkeypatch):
    session_id, document_id, repo, store = _session()
    entered, release = threading.Event(), threading.Event()

    def blocking_failure(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        raise RuntimeError("artifact worker failed after cancellation")

    monkeypatch.setattr(document_service, "delete_document", blocking_failure)

    async def scenario():
        gate = get_scope_gate(session_id)
        task = asyncio.create_task(
            delete_owned_document(session_id, document_id, USER, repo, store)
        )
        await _wait_until(entered.is_set)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)

        assert gate.is_broken() is False
        assert gate.has_writer is False
        # Compensation ran after the worker finished; the DB row was never touched.
        assert await repo.get(session_id, document_id, USER) is not None
        assert upload_path(session_id, document_id, "pdf").exists()

    asyncio.run(scenario())


def test_cancel_then_compensation_failure_reports_broken_503(monkeypatch):
    session_id, document_id, repo, store = _session()
    entered, release = threading.Event(), threading.Event()

    def blocking_failure(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        raise RuntimeError("artifact worker failed after cancellation")

    def restore_failure(*args, **kwargs):
        raise OSError("object store unavailable during compensation")

    monkeypatch.setattr(document_service, "delete_document", blocking_failure)
    monkeypatch.setattr(store, "restore_deletion", restore_failure)

    async def scenario():
        gate = get_scope_gate(session_id)
        task = asyncio.create_task(
            delete_owned_document(session_id, document_id, USER, repo, store)
        )
        await _wait_until(entered.is_set)
        task.cancel()
        release.set()
        with pytest.raises(AppError) as exc:
            await asyncio.wait_for(task, 5)
        assert exc.value.status_code == 503
        assert exc.value.code == "SCOPE_INCONSISTENT"
        assert gate.is_broken() is True
        assert gate.has_writer is False

    asyncio.run(scenario())


# --------------------------------------------------------------------------- [C]
def test_repeated_cancellation_during_db_delete_marks_broken_without_restore():
    session_id, document_id, repo, store = _recording_session()
    entered, release = threading.Event(), threading.Event()
    original = repo.inner.delete

    async def slow_delete(*args, **kwargs):
        entered.set()
        while not release.is_set():
            await asyncio.sleep(0.01)
        return await original(*args, **kwargs)

    repo.inner.delete = slow_delete

    async def scenario():
        gate = get_scope_gate(session_id)
        task = asyncio.create_task(
            delete_owned_document(session_id, document_id, USER, repo, store)
        )
        await _wait_until(entered.is_set)
        task.cancel()
        await asyncio.sleep(0.02)
        task.cancel()  # second cancellation is a no-op, never a restore trigger
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)

        assert gate.is_broken() is True
        assert gate.has_writer is False
        assert store.restores == []
        # Artifacts were already deleted and are never restored after the DB attempt.
        assert upload_path(session_id, document_id, "pdf").exists() is False

        release.set()

        async def row_is_gone():
            return await repo.get(session_id, document_id, USER) is None

        while not await row_is_gone():
            await asyncio.sleep(0.01)

    try:
        asyncio.run(scenario())
    finally:
        release.set()


# --------------------------------------------------------------------------- [D]
def test_post_db_verify_failure_on_none_path_is_503_not_404(monkeypatch):
    session_id, document_id, repo, store = _recording_session()
    original = repo.inner.delete
    calls = 0

    async def remove_then_none(*args, **kwargs):
        await original(*args, **kwargs)
        return None

    repo.inner.delete = remove_then_none
    original_verify = vector_store.assert_document_absent

    def fail_after_db(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:  # pre-DB verification succeeds
            return original_verify(*args, **kwargs)
        raise AppError(503, "SCOPE_INCONSISTENT", "forced post-DB failure")

    monkeypatch.setattr(vector_store, "assert_document_absent", fail_after_db)

    async def scenario():
        with pytest.raises(AppError) as exc:
            await delete_owned_document(session_id, document_id, USER, repo, store)
        assert exc.value.status_code == 503
        assert exc.value.code == "SCOPE_INCONSISTENT"
        assert calls == 2
        assert get_scope_gate(session_id).is_broken() is True
        assert store.restores == []

    asyncio.run(scenario())


# --------------------------------------------------------------------------- [E]
def test_shutdown_drain_with_blocked_deletion_worker():
    session_id, document_id, repo, store = _session()
    entered, release = threading.Event(), threading.Event()
    original = document_service.delete_document

    def blocking_delete(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    document_service.delete_document, saved = blocking_delete, document_service.delete_document

    async def scenario():
        registry = get_worker_registry()
        gate = get_scope_gate(session_id)
        task = asyncio.create_task(
            delete_owned_document(session_id, document_id, USER, repo, store)
        )
        try:
            await _wait_until(entered.is_set)
            registry.begin_shutdown()
            assert await registry.drain(0.05) is False
            assert registry.active_count() == 1
            assert gate.has_writer is True

            release.set()
            assert await registry.drain(5) is True
            assert await asyncio.wait_for(task, 5) == document_id
            assert gate.has_writer is False
            assert gate.is_broken() is False
        finally:
            release.set()
            document_service.delete_document = saved

    try:
        asyncio.run(scenario())
    finally:
        document_service.delete_document = saved
        release.set()


# --------------------------------------------------------------------------- [F] / [G]
def test_recorder_sanity_pre_db_failure_does_compensate(monkeypatch):
    session_id, document_id, repo, store = _recording_session()
    original_verify = store.inner.verify_deletion
    calls = 0

    def verify_failure(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:  # only the post-mutation check fails; compensation's read-back passes
            raise OSError("verification could not read the store")
        return original_verify(*args, **kwargs)

    monkeypatch.setattr(store.inner, "verify_deletion", verify_failure)

    async def scenario():
        with pytest.raises(OSError):
            await delete_owned_document(session_id, document_id, USER, repo, store)
        assert store.restores == [False], "pre-DB failure must compensate before any DB attempt"
        assert repo.db_attempted is False

    asyncio.run(scenario())


def test_no_restore_after_db_attempt_across_failure_paths(monkeypatch):
    """[F] Cancellation, ambiguity, repeated cancellation and post-DB verify failure."""
    outcomes: list[list[bool]] = []

    # Ambiguous DB exception with the row still present -> BROKEN, no restore.
    session_id, document_id, repo, store = _recording_session()

    async def explode(*args, **kwargs):
        raise RuntimeError("database connection lost")

    repo.inner.delete = explode

    async def ambiguous():
        with pytest.raises(AppError) as exc:
            await delete_owned_document(session_id, document_id, USER, repo, store)
        assert exc.value.code == "SCOPE_INCONSISTENT"
        assert get_scope_gate(session_id).is_broken() is True
        outcomes.append(store.restores)

    asyncio.run(ambiguous())

    # Lost response after a committed delete -> confirmed absent, success, no restore.
    session_id, document_id, repo, store = _recording_session()
    original = repo.inner.delete

    async def commit_then_raise(*args, **kwargs):
        await original(*args, **kwargs)
        raise ConnectionError("response lost after commit")

    repo.inner.delete = commit_then_raise

    async def lost_response():
        assert (
            await delete_owned_document(session_id, document_id, USER, repo, store)
            == document_id
        )
        outcomes.append(store.restores)

    asyncio.run(lost_response())

    assert all(restores == [] for restores in outcomes)


# ------------------------------------------- Task 7: pre-DB verify vs compensation outcome
def _failing_vector_verify(_session_id, _document_id, _removed):
    raise OSError("vector store could not be read")


def test_pre_db_verify_failure_with_verified_compensation_keeps_the_scope_usable(monkeypatch):
    session_id, document_id, repo, store = _session()
    monkeypatch.setattr(vector_store, "assert_document_absent", _failing_vector_verify)

    async def scenario():
        with pytest.raises(AppError) as exc:
            await delete_owned_document(session_id, document_id, USER, repo, store)
        assert exc.value.status_code == 503
        assert exc.value.code == "SCOPE_INCONSISTENT"

        gate = get_scope_gate(session_id)
        # restore_deletion verified the exact pre-deletion snapshot, so the scope is whole.
        assert gate.is_broken() is False
        assert gate.has_writer is False
        assert await repo.get(session_id, document_id, USER) is not None
        assert upload_path(session_id, document_id, "pdf").exists()

    asyncio.run(scenario())


def test_pre_db_verify_failure_with_failed_compensation_stays_broken(monkeypatch):
    session_id, document_id, repo, store = _session()
    monkeypatch.setattr(vector_store, "assert_document_absent", _failing_vector_verify)

    def restore_failure(*_args, **_kwargs):
        raise OSError("object store unavailable during compensation")

    monkeypatch.setattr(store, "restore_deletion", restore_failure)

    async def scenario():
        with pytest.raises(AppError) as exc:
            await delete_owned_document(session_id, document_id, USER, repo, store)
        assert exc.value.status_code == 503
        assert exc.value.code == "SCOPE_INCONSISTENT"

        gate = get_scope_gate(session_id)
        assert gate.is_broken() is True
        assert gate.has_writer is False

    asyncio.run(scenario())
