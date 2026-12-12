"""H-02: expensive auth work and deletion artifact I/O run off the event loop.

The tests compare thread identifiers: the event-loop thread must never execute Argon2,
email delivery, or the synchronous artifact-store calls.
"""
import asyncio
import threading
import uuid

import pytest

from app.auth import passwords, service
from app.auth.repository import MemoryAuthRepository
from app.config import Settings, get_settings
from app.schemas import DocumentOut, DocumentStatus
from app.services.deletion import delete_owned_document
from app.services.document_repo import DocumentRecord, MemoryDocumentRepository
from app.services.documents import _save_registry
from app.services.paths import upload_path
from app.storage.artifacts import LocalArtifactStore
from app.storage.keys import object_key

PASSWORD = "CorrectHorseBatteryStaple42"
EMAIL = "offload@example.com"
USER = str(uuid.uuid4())


class RecordingSender:
    def __init__(self):
        self.threads = []

    def send_verification(self, email, token, settings):
        self.threads.append(threading.get_ident())
        return True

    def send_password_reset(self, email, token, settings):
        self.threads.append(threading.get_ident())
        return True


async def _wait_until(predicate, timeout=5.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not reached in time")
        await asyncio.sleep(0.01)


# --------------------------------------------------------------------------- auth
def test_password_hashing_and_email_delivery_run_off_the_event_loop(monkeypatch):
    main_thread = threading.get_ident()
    hashed_on = []

    def fake_hash(password):
        hashed_on.append(threading.get_ident())
        return "fake-argon2-hash"

    monkeypatch.setattr(passwords, "hash_password", fake_hash)
    sender = RecordingSender()
    repo = MemoryAuthRepository()
    settings = Settings(
        _env_file=None,
        app_env="development",
        jwt_secret="j" * 48,
        email_provider="",
    )

    result = asyncio.run(service.signup(repo, sender, settings, EMAIL, PASSWORD))

    assert result.email_sent is True
    assert hashed_on and hashed_on[0] != main_thread
    assert sender.threads and sender.threads[0] != main_thread


def test_cancelled_password_work_keeps_its_permit_until_the_thread_finishes(monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def blocking_hash(password):
        entered.set()
        assert release.wait(5)
        return "fake-argon2-hash"

    monkeypatch.setattr(passwords, "hash_password", blocking_hash)
    repo = MemoryAuthRepository()
    settings = Settings(
        _env_file=None,
        app_env="development",
        jwt_secret="j" * 48,
        email_provider="",
    )

    async def scenario():
        semaphore = service._loop_semaphore(
            service._password_semaphores, service._PASSWORD_LIMIT
        )
        task = asyncio.create_task(
            service.signup(repo, RecordingSender(), settings, EMAIL, PASSWORD)
        )
        try:
            await _wait_until(entered.is_set)
            # The permit is held by the awaiting operation while the worker thread runs.
            assert semaphore._value == service._PASSWORD_LIMIT - 1
            task.cancel()
            await asyncio.sleep(0.1)
            # Cancelling the request must NOT release the permit while Argon2 runs.
            assert semaphore._value == service._PASSWORD_LIMIT - 1
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        assert semaphore._value == service._PASSWORD_LIMIT

    asyncio.run(scenario())


# --------------------------------------------------------------------------- deletion
class ThreadRecordingStore(LocalArtifactStore):
    def __init__(self):
        super().__init__()
        self.threads = []

    def validate_deletion_target(self, *args, **kwargs):
        self.threads.append(threading.get_ident())
        return super().validate_deletion_target(*args, **kwargs)

    def prepare_deletion(self, *args, **kwargs):
        self.threads.append(threading.get_ident())
        return super().prepare_deletion(*args, **kwargs)

    def delete_document(self, *args, **kwargs):
        self.threads.append(threading.get_ident())
        return super().delete_document(*args, **kwargs)

    def verify_deletion(self, *args, **kwargs):
        self.threads.append(threading.get_ident())
        return super().verify_deletion(*args, **kwargs)


def _deletion_session():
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
    return session_id, document_id, repo, ThreadRecordingStore()


def test_deletion_artifact_calls_run_off_the_event_loop(monkeypatch, tmp_path):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("INDEX_SIGNING_KEY", "k" * 48)
    get_settings.cache_clear()
    try:
        main_thread = threading.get_ident()
        session_id, document_id, repo, store = _deletion_session()

        deleted = asyncio.run(
            delete_owned_document(session_id, document_id, USER, repo, store)
        )

        assert deleted == document_id
        assert len(store.threads) >= 4
        assert all(thread_id != main_thread for thread_id in store.threads)
    finally:
        get_settings.cache_clear()
