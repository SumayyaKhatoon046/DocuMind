"""MOCK tests for server-generated keys and the R2 adapter. No network or bucket is used."""
import asyncio
import json
import uuid

import pytest

from app.config import Settings, get_settings
from app.errors import AppError
from app.security.signed_io import write_signed
from app.services.document_repo import DocumentRecord, MemoryDocumentRepository
from app.services.deletion import delete_owned_document
from app.services.paths import registry_path, upload_path
from app.storage.artifacts import R2ArtifactStore
from app.storage.keys import document_prefix, object_key, session_object_key, validate_key
from app.storage.r2 import ObjectNotFound, ObjectStoreError, R2Client

@pytest.fixture(autouse=True)
def _clear_settings_cache():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


USER_A = str(uuid.uuid4())
USER_B = str(uuid.uuid4())
SESSION = str(uuid.uuid4())
DOCUMENT = str(uuid.uuid4())


def _settings(tmp_path, **overrides):
    values = {
        "r2_account_id": "account",
        "r2_access_key_id": "access-key-not-real",
        "r2_secret_access_key": "secret-not-real",
        "r2_bucket": "bucket",
        "r2_endpoint": "https://account.r2.cloudflarestorage.com",
        "storage_dir": str(tmp_path),
        "index_signing_key": "k" * 48,
    }
    values.update(overrides)
    return Settings(**values)


class FakeHttpResponse:
    def __init__(self, status_code=200, content=b""):
        self.status_code = status_code
        self.content = content


class FakeHttpClient:
    """Records signed requests and stores objects in memory."""

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.calls: list[tuple[str, str]] = []
        self.fail: dict[str, int] = {}

    def request(self, method, url, headers, content, timeout):
        assert headers["Authorization"].startswith("AWS4-HMAC-SHA256 ")
        # URL is https://host/<bucket>/<key...>
        key = url.split("/", 4)[4]
        self.calls.append((method, key))
        if key in self.fail:
            status = self.fail[key]
            del self.fail[key]
            return FakeHttpResponse(status)
        if method == "PUT":
            self.objects[key] = content
            return FakeHttpResponse(200)
        if method == "GET":
            if key not in self.objects:
                return FakeHttpResponse(404)
            return FakeHttpResponse(200, self.objects[key])
        if method == "DELETE":
            self.objects.pop(key, None)
            return FakeHttpResponse(204)
        raise AssertionError(method)


def _store(tmp_path, http=None):
    http = http or FakeHttpClient()
    settings = _settings(tmp_path)
    client = R2Client(settings, http)  # type: ignore[arg-type]
    return R2ArtifactStore(settings, client), http


# --------------------------------------------------------------------------- key safety
def test_object_keys_are_server_generated_and_ignore_client_filenames():
    key = object_key(USER_A, DOCUMENT, "upload.pdf")
    assert key == f"users/{USER_A}/documents/{DOCUMENT}/upload.pdf"
    assert "../../evil.pdf" not in key
    assert document_prefix(USER_A, DOCUMENT) in key


@pytest.mark.parametrize(
    "key",
    [
        "../outside",
        "users/../outside",
        "/absolute",
        "C:\\absolute",
        "users/x\x00y",
        "users/x\\y",
        "users//double",
        "users/%2e%2e/x",
    ],
)
def test_validate_key_rejects_traversal_and_absolute_paths(key):
    with pytest.raises(AppError) as exc:
        validate_key(key)
    assert exc.value.code == "INVALID_OBJECT_KEY"


def test_validate_key_rejects_keys_outside_caller_prefix():
    with pytest.raises(AppError) as exc:
        validate_key(f"users/{USER_B}/documents/{DOCUMENT}/upload.pdf", prefix=f"users/{USER_A}")
    assert exc.value.code == "INVALID_OBJECT_KEY"


def test_session_object_keys_stay_under_the_owner_prefix():
    key = session_object_key(USER_A, SESSION, "index.faiss")
    assert key.startswith(f"users/{USER_A}/sessions/{SESSION}/")


# --------------------------------------------------------------------------- R2 adapter
def test_r2_put_get_delete_uses_the_generated_key(tmp_path):
    store, http = _store(tmp_path)
    key = object_key(USER_A, DOCUMENT, "upload.pdf")
    client = store._client

    client.put(key, b"%PDF-fake")
    assert http.objects[key] == b"%PDF-fake"
    assert client.get(key) == b"%PDF-fake"
    client.delete(key)
    assert key not in http.objects
    with pytest.raises(ObjectNotFound):
        client.get(key)


def test_r2_errors_are_generic_and_do_not_leak_credentials(tmp_path):
    store, http = _store(tmp_path)
    key = object_key(USER_A, DOCUMENT, "upload.pdf")
    http.fail[key] = 403

    with pytest.raises(ObjectStoreError) as exc:
        store._client.put(key, b"%PDF-fake")
    assert "access-key" not in str(exc.value)
    assert "secret" not in str(exc.value)


def test_two_users_cannot_read_each_others_objects(tmp_path):
    store, _ = _store(tmp_path)
    own = object_key(USER_A, DOCUMENT, "upload.pdf")
    other = object_key(USER_B, DOCUMENT, "upload.pdf")
    store._client.put(own, b"alice")
    store._client.put(other, b"bob")
    assert store._client.get(own) == b"alice"
    assert store._client.get(other) == b"bob"
    assert own != other


def test_failed_object_delete_is_reported(tmp_path):
    store, http = _store(tmp_path)
    key = object_key(USER_A, DOCUMENT, "upload.pdf")
    store._client.put(key, b"%PDF-fake")
    http.fail[key] = 403
    with pytest.raises(ObjectStoreError):
        store._client.delete(key)
    assert key in http.objects  # nothing was silently discarded


# --------------------------------------------------------------------------- consistency
def test_partial_delete_restores_metadata_and_upload(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("INDEX_SIGNING_KEY", "k" * 48)
    get_settings.cache_clear()
    store, http = _store(tmp_path)
    client = store._client
    key = object_key(USER_A, DOCUMENT, "upload.pdf")
    client.put(key, b"%PDF-fake")

    path = upload_path(SESSION, DOCUMENT, "pdf")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"%PDF-fake")
    registry = registry_path(SESSION)
    registry.parent.mkdir(parents=True, exist_ok=True)
    write_signed(registry, json.dumps({"documents": []}).encode())

    repo = MemoryDocumentRepository()
    repo.seed(
        DocumentRecord(
            document_id=DOCUMENT,
            session_id=SESSION,
            user_id=USER_A,
            filename="a.pdf",
            file_type="pdf",
            size_bytes=9,
            object_key=key,
            status="ready",
            created_at="2026-01-01T00:00:00+00:00",
        )
    )
    http.fail[key] = 403

    with pytest.raises(ObjectStoreError):
        asyncio.run(delete_owned_document(SESSION, DOCUMENT, USER_A, repo, store))

    assert key in http.objects, "the object must be restored when deletion fails"
    assert await_repo_get(repo) is not None, "the DB row must remain when deletion fails"
    assert registry.exists() and path.exists(), "the local cache must be restored too"


def await_repo_get(repo):
    return asyncio.run(repo.get(SESSION, DOCUMENT, USER_A))
