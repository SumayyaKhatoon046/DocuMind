"""MOCK tests for server-generated keys and the R2 adapter. No network or bucket is used."""
import asyncio
import hashlib
import json
import logging
import uuid

import pytest

from app.config import Settings, get_settings
from app.errors import AppError
from app.schemas import DocumentOut, DocumentStatus
from app.security.integrity import compute_signature, sig_path
from app.security.signed_io import write_signed
from app.services.document_repo import DocumentRecord, MemoryDocumentRepository
from app.services import documents as document_service
from app.services.deletion import delete_owned_document
from app.services.documents import _load_registry, _save_registry
from app.services.locks import get_scope_gate
from app.services.paths import chunks_path, index_path, registry_path, session_dir, upload_path
from app.storage.artifacts import (
    SESSION_ARTIFACTS,
    SESSION_ARTIFACT_LABELS,
    ArtifactConsistencyError,
    ArtifactSnapshot,
    LocalArtifactStore,
    R2ArtifactStore,
    build_artifact_store,
)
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
    """Records signed requests and stores objects in memory.

    ``fail`` fails the next request for a key regardless of method. ``fail_methods`` fails
    the next request for one (method, key) pair, which lets a test keep the snapshot GETs
    healthy while injecting a failure into a later PUT or DELETE. ``fail_always`` keeps
    failing the same pair, so a compensation attempt fails too. ``ignore_put`` returns 200
    for a PUT without storing the bytes, simulating a store that reports success but does
    not actually persist them (caught by read-back verification).
    """

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.calls: list[tuple[str, str]] = []
        self.fail: dict[str, int] = {}
        self.fail_methods: dict[tuple[str, str], int] = {}
        self.fail_always: dict[tuple[str, str], int] = {}
        self.ignore_put: set[str] = set()

    def request(self, method, url, headers, content, timeout):
        assert headers["Authorization"].startswith("AWS4-HMAC-SHA256 ")
        # URL is https://host/<bucket>/<key...>
        key = url.split("/", 4)[4]
        self.calls.append((method, key))
        status = self.fail_always.get((method, key))
        if status is None:
            status = self.fail_methods.pop((method, key), None)
        if status is None:
            status = self.fail.pop(key, None)
        if status is not None:
            return FakeHttpResponse(status)
        if method == "PUT":
            if key not in self.ignore_put:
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


def _filebase_settings(tmp_path, **overrides):
    values = {
        "r2_account_id": "",
        "r2_endpoint": "https://s3.filebase.io",
        "r2_region": "auto",
        "r2_bucket": "documind-artifacts",
    }
    values.update(overrides)
    return _settings(tmp_path, **values)


def test_filebase_uses_path_style_url_and_auto_region(tmp_path):
    http = FakeHttpClient()
    client = R2Client(_filebase_settings(tmp_path), http)  # type: ignore[arg-type]
    key = object_key(USER_A, DOCUMENT, "upload.pdf")

    url = client._url(key)
    assert url == f"https://s3.filebase.io/documind-artifacts/{key}"

    headers = client._headers("PUT", url, b"data")
    assert headers["Host"] == "s3.filebase.io"
    assert "/auto/s3/aws4_request" in headers["Authorization"]


def test_filebase_needs_no_account_id_with_an_explicit_endpoint(tmp_path):
    R2Client(_filebase_settings(tmp_path)).require_configured()

    with pytest.raises(ObjectStoreError):
        R2Client(_filebase_settings(tmp_path, r2_secret_access_key="")).require_configured()


def test_filebase_put_get_delete_roundtrip(tmp_path):
    http = FakeHttpClient()
    client = R2Client(_filebase_settings(tmp_path), http)  # type: ignore[arg-type]
    key = object_key(USER_A, DOCUMENT, "upload.pdf")

    client.put(key, b"%PDF-fake")
    assert client.get(key) == b"%PDF-fake"
    client.delete(key)
    with pytest.raises(ObjectNotFound):
        client.get(key)


@pytest.mark.parametrize(
    "overrides",
    [{"r2_bucket": ""}, {"r2_access_key_id": ""}, {"r2_secret_access_key": ""}],
)
def test_filebase_missing_required_value_fails_closed(tmp_path, overrides):
    with pytest.raises(ObjectStoreError):
        R2Client(_filebase_settings(tmp_path, **overrides)).require_configured()


def test_non_https_endpoint_is_rejected(tmp_path):
    with pytest.raises(ObjectStoreError, match="https"):
        R2Client(_filebase_settings(tmp_path, r2_endpoint="http://s3.filebase.io"))


def test_derived_cloudflare_endpoint_still_requires_account_id(tmp_path):
    # No explicit endpoint: the account ID is what derives the host, so it is required.
    with pytest.raises(ObjectStoreError):
        R2Client(_filebase_settings(tmp_path, r2_endpoint="")).require_configured()
    client = R2Client(
        _filebase_settings(tmp_path, r2_endpoint="", r2_account_id="acc-123")
    )
    client.require_configured()
    key = object_key(USER_A, DOCUMENT, "upload.pdf")
    assert client._url(key).startswith("https://acc-123.r2.cloudflarestorage.com/")


def test_build_artifact_store_refuses_unconfigured_r2_without_local_fallback(tmp_path, monkeypatch):
    for name in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET", "R2_ENDPOINT"):
        monkeypatch.setenv(name, "")
    settings = Settings(_env_file=None, storage_backend="r2", storage_dir=str(tmp_path))
    with pytest.raises(ObjectStoreError):
        build_artifact_store(settings)


def test_storage_settings_defaults_match_deployment_docs(monkeypatch):
    for name in (
        "STORAGE_BACKEND",
        "R2_ACCOUNT_ID",
        "R2_ACCESS_KEY_ID",
        "R2_SECRET_ACCESS_KEY",
        "R2_BUCKET",
        "R2_ENDPOINT",
        "R2_REGION",
        "R2_REQUEST_TIMEOUT_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)
    settings = Settings(_env_file=None)
    assert settings.storage_backend == "local"
    assert settings.r2_region == "auto"
    assert settings.r2_request_timeout_seconds == 15.0
    assert settings.r2_endpoint == ""
    assert settings.r2_account_id == ""


def test_r2_failures_never_log_or_raise_credential_values(tmp_path, monkeypatch, caplog):
    import httpx

    monkeypatch.setattr("app.storage.r2.time.sleep", lambda _seconds: None)
    access_sentinel = "ACCESS-SENTINEL-67890"
    secret_sentinel = "SECRET-SENTINEL-12345"
    settings = _filebase_settings(
        tmp_path,
        r2_access_key_id=access_sentinel,
        r2_secret_access_key=secret_sentinel,
    )
    http = FakeHttpClient()
    client = R2Client(settings, http)  # type: ignore[arg-type]
    key = object_key(USER_A, DOCUMENT, "upload.pdf")
    texts: list[str] = []

    with caplog.at_level(logging.WARNING, logger="documind"):
        http.fail[key] = 403
        with pytest.raises(ObjectStoreError) as put_exc:
            client.put(key, b"%PDF-fake")
        texts.append(str(put_exc.value))

        # fail_always (not one-shot fail) so every GET retry sees the 500.
        http.fail_always[key] = 500
        with pytest.raises(ObjectStoreError) as get_exc:
            client.get(key)
        texts.append(str(get_exc.value))

        del http.fail_always[key]

        def boom(*_args, **_kwargs):
            raise httpx.ConnectError("connection refused")

        monkeypatch.setattr(http, "request", boom)
        with pytest.raises(ObjectStoreError) as delete_exc:
            client.delete(key)
        texts.append(str(delete_exc.value))

    for text in [*texts, caplog.text]:
        assert access_sentinel not in text
        assert secret_sentinel not in text


def test_r2_errors_are_generic_and_do_not_leak_credentials(tmp_path):
    store, http = _store(tmp_path)
    key = object_key(USER_A, DOCUMENT, "upload.pdf")
    http.fail[key] = 403

    with pytest.raises(ObjectStoreError) as exc:
        store._client.put(key, b"%PDF-fake")
    assert "access-key" not in str(exc.value)
    assert "secret" not in str(exc.value)


def test_r2_store_refuses_missing_credentials_instead_of_falling_back(tmp_path):
    settings = Settings(_env_file=None, storage_backend="r2", storage_dir=str(tmp_path))

    with pytest.raises(ObjectStoreError):
        R2ArtifactStore(settings)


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
def _seed_r2_document(
    tmp_path,
    store,
    http,
    *,
    with_upload=True,
    session_id=SESSION,
    document_id=DOCUMENT,
):
    """Put a signed registry (and optionally the upload) into both R2 and the local cache."""
    key = object_key(USER_A, document_id, "upload.pdf")
    path = upload_path(session_id, document_id, "pdf")
    path.parent.mkdir(parents=True, exist_ok=True)
    if with_upload:
        path.write_bytes(b"%PDF-fake")
    else:
        path.unlink(missing_ok=True)
    registry = registry_path(session_id)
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
    store.persist_session(session_id, USER_A)
    if with_upload:
        store.persist_document(session_id, USER_A, document_id, "pdf")

    repo = MemoryDocumentRepository()
    repo.seed(
        DocumentRecord(
            document_id=document_id,
            session_id=session_id,
            user_id=USER_A,
            filename="a.pdf",
            file_type="pdf",
            size_bytes=9,
            object_key=key,
            status="ready",
            created_at="2026-01-01T00:00:00+00:00",
        )
    )
    return key, path, registry, repo


def test_partial_delete_restores_metadata_and_upload(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("INDEX_SIGNING_KEY", "k" * 48)
    get_settings.cache_clear()
    store, http = _store(tmp_path)
    key, path, registry, repo = _seed_r2_document(tmp_path, store, http)
    expected_objects = dict(http.objects)
    expected_registry = registry.read_bytes()
    expected_upload = path.read_bytes()

    # The upload DELETE fails after the registry has already been rewritten in R2, so this
    # exercises real compensation rather than a failure before any mutation.
    http.fail_methods[("DELETE", key)] = 403

    with pytest.raises(ObjectStoreError):
        asyncio.run(delete_owned_document(SESSION, DOCUMENT, USER_A, repo, store))

    assert http.objects == expected_objects, "durable R2 bytes must be restored exactly"
    assert await_repo_get(repo) is not None, "the DB row must remain when deletion fails"
    assert registry.read_bytes() == expected_registry
    assert path.read_bytes() == expected_upload
    assert get_scope_gate(SESSION).is_broken() is False


def test_r2_snapshot_comes_from_durable_store_not_local_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("INDEX_SIGNING_KEY", "k" * 48)
    get_settings.cache_clear()
    store, http = _store(tmp_path)
    key, _, _, _ = _seed_r2_document(tmp_path, store, http)
    expected = dict(http.objects)

    # Simulate a restart: the local cache is gone, but durable R2 still has the session.
    for path in session_dir(SESSION).rglob("*"):
        if path.is_file():
            path.unlink()

    snapshot = store.prepare_deletion(SESSION, USER_A, DOCUMENT, "pdf")

    assert snapshot.session == {
        label: expected[session_object_key(USER_A, SESSION, label)]
        for label in ("documents.json", "documents.json.sig")
    }
    assert snapshot.upload_present is True and snapshot.upload == b"%PDF-fake"
    assert http.objects == expected, "taking a snapshot must not mutate durable R2"
    assert registry_path(SESSION).exists() and upload_path(SESSION, DOCUMENT, "pdf").exists()
    assert registry_path(SESSION).read_bytes() == expected[
        session_object_key(USER_A, SESSION, "documents.json")
    ]


def test_r2_snapshot_error_aborts_before_any_mutation(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("INDEX_SIGNING_KEY", "k" * 48)
    get_settings.cache_clear()
    store, http = _store(tmp_path)
    key, path, registry, repo = _seed_r2_document(tmp_path, store, http)
    expected = dict(http.objects)
    registry_bytes = registry.read_bytes()
    upload_bytes = path.read_bytes()
    gate = get_scope_gate(SESSION)

    http.fail_always[("GET", session_object_key(USER_A, SESSION, "documents.json"))] = 500
    with pytest.raises(ObjectStoreError):
        asyncio.run(delete_owned_document(SESSION, DOCUMENT, USER_A, repo, store))

    assert http.objects == expected, "a snapshot read failure must not mutate R2"
    assert asyncio.run(repo.get(SESSION, DOCUMENT, USER_A)) is not None
    assert registry.read_bytes() == registry_bytes and path.read_bytes() == upload_bytes
    assert gate.is_broken() is False
    assert key in http.objects


def test_partial_r2_persist_failure_is_compensated_and_verified(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("INDEX_SIGNING_KEY", "k" * 48)
    get_settings.cache_clear()
    store, http = _store(tmp_path)
    key, path, registry, repo = _seed_r2_document(tmp_path, store, http)
    expected_objects = dict(http.objects)
    expected_registry = registry.read_bytes()
    gate = get_scope_gate(SESSION)

    # persist_session writes documents.json first and its signature second; failing the
    # second PUT leaves a half-written durable session that compensation must repair.
    http.fail_methods[("PUT", session_object_key(USER_A, SESSION, "documents.json.sig"))] = 500
    with pytest.raises(ObjectStoreError):
        asyncio.run(delete_owned_document(SESSION, DOCUMENT, USER_A, repo, store))

    assert http.objects == expected_objects, "every R2 byte must match the pre-delete snapshot"
    assert registry.read_bytes() == expected_registry
    assert path.read_bytes() == b"%PDF-fake"
    assert asyncio.run(repo.get(SESSION, DOCUMENT, USER_A)) is not None
    assert key in http.objects
    assert gate.is_broken() is False
    # Activity is allowed again after a verified compensation.
    assert [
        doc.document_id
        for doc in document_service.list_documents(
            SESSION, user_id=USER_A, artifact_store=store
        )
    ] == [DOCUMENT]


def test_compensation_failure_marks_scope_broken_and_blocks_activity(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("INDEX_SIGNING_KEY", "k" * 48)
    get_settings.cache_clear()
    store, http = _store(tmp_path)
    session_id, document_id = str(uuid.uuid4()), str(uuid.uuid4())
    _, _, _, repo = _seed_r2_document(
        tmp_path, store, http, session_id=session_id, document_id=document_id
    )
    gate = get_scope_gate(session_id)

    # Persist fails on the signature, and every compensation PUT of that key fails too.
    http.fail_always[("PUT", session_object_key(USER_A, session_id, "documents.json.sig"))] = 500
    with pytest.raises(AppError) as exc:
        asyncio.run(delete_owned_document(session_id, document_id, USER_A, repo, store))

    assert exc.value.status_code == 503
    assert exc.value.code == "SCOPE_INCONSISTENT"
    assert gate.is_broken() is True
    # BROKEN is enforced by the gate before any artifact read or write.
    for action in (
        lambda: document_service.list_documents(session_id, user_id=USER_A, artifact_store=store),
        lambda: document_service.get_document(
            session_id, document_id, user_id=USER_A, artifact_store=store
        ),
    ):
        with pytest.raises(AppError) as blocked:
            action()
        assert blocked.value.status_code == 503
        assert blocked.value.code == "SCOPE_INCONSISTENT"


def test_r2_restore_deletion_is_exact_and_removes_extra_keys(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("INDEX_SIGNING_KEY", "k" * 48)
    get_settings.cache_clear()
    store, http = _store(tmp_path)
    labels = [label for label in SESSION_ARTIFACT_LABELS if label != "index.faiss.sig"]
    snapshot = ArtifactSnapshot(
        session={label: f"snapshot-{label}".encode() for label in labels},
        upload=b"%PDF-snapshot",
        upload_present=True,
    )

    for label in SESSION_ARTIFACT_LABELS:
        http.objects[session_object_key(USER_A, SESSION, label)] = b"stale"
    http.objects[session_object_key(USER_A, SESSION, "index.faiss.sig")] = b"extra"
    http.objects[object_key(USER_A, DOCUMENT, "upload.pdf")] = b"stale-upload"

    store.restore_deletion(SESSION, USER_A, DOCUMENT, "pdf", snapshot)

    assert {
        label: http.objects.get(session_object_key(USER_A, SESSION, label)) for label in labels
    } == snapshot.session
    assert session_object_key(USER_A, SESSION, "index.faiss.sig") not in http.objects
    assert http.objects[object_key(USER_A, DOCUMENT, "upload.pdf")] == b"%PDF-snapshot"
    for label in SESSION_ARTIFACT_LABELS:
        path = {
            "documents.json": registry_path(SESSION),
            "chunks.json": chunks_path(SESSION),
            "index.faiss": index_path(SESSION),
        }[label.replace(".sig", "")]
        if label.endswith(".sig"):
            path = sig_path(path)
        if label in snapshot.session:
            assert path.read_bytes() == snapshot.session[label]
        else:
            assert not path.exists()
    store.verify_deletion(SESSION, USER_A, DOCUMENT, "pdf", snapshot)


def test_r2_restore_fails_readback_when_put_is_not_durable(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("INDEX_SIGNING_KEY", "k" * 48)
    get_settings.cache_clear()
    store, http = _store(tmp_path)
    snapshot = ArtifactSnapshot(
        session={"documents.json": b"original"}, upload=None, upload_present=False
    )
    key = session_object_key(USER_A, SESSION, "documents.json")
    http.objects[key] = b"unexpected"
    http.ignore_put.add(key)  # PUT reports 200 but does not store the bytes

    with pytest.raises(ArtifactConsistencyError):
        store.restore_deletion(SESSION, USER_A, DOCUMENT, "pdf", snapshot)


def test_cold_cache_r2_deletion_succeeds_instead_of_404(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("INDEX_SIGNING_KEY", "k" * 48)
    get_settings.cache_clear()
    store, http = _store(tmp_path)
    session_id, document_id = str(uuid.uuid4()), str(uuid.uuid4())
    key, _, _, repo = _seed_r2_document(
        tmp_path, store, http, session_id=session_id, document_id=document_id
    )
    for path in session_dir(session_id).rglob("*"):
        if path.is_file():
            path.unlink()

    deleted = asyncio.run(
        delete_owned_document(session_id, document_id, USER_A, repo, store)
    )

    assert deleted == document_id
    assert key not in http.objects
    assert asyncio.run(repo.get(session_id, document_id, USER_A)) is None
    assert _load_registry(session_id) == []
    assert get_scope_gate(session_id).is_broken() is False


def await_repo_get(repo):
    return asyncio.run(repo.get(SESSION, DOCUMENT, USER_A))


# --------------------------------------------------------------------------- local backend
def _local_session(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("INDEX_SIGNING_KEY", "k" * 48)
    get_settings.cache_clear()
    return str(uuid.uuid4()), str(uuid.uuid4())


def _write_local_doc(session_id, document_id, *, with_index=False):
    registry = registry_path(session_id)
    registry.parent.mkdir(parents=True, exist_ok=True)
    write_signed(
        registry,
        json.dumps(
            {
                "version": 1,
                "session_id": session_id,
                "documents": [
                    DocumentOut(
                        document_id=document_id,
                        filename="a.pdf",
                        file_type="pdf",
                        size_bytes=9,
                        status=DocumentStatus.READY,
                        created_at="2026-01-01T00:00:00+00:00",
                        updated_at="2026-01-01T00:00:00+00:00",
                    ).model_dump(mode="json")
                ]
            }
        ).encode(),
    )
    upload = upload_path(session_id, document_id, "pdf")
    upload.parent.mkdir(parents=True, exist_ok=True)
    upload.write_bytes(b"%PDF-fake")
    if with_index:
        chunks_path(session_id).write_bytes(b"chunks")
        sig_path(chunks_path(session_id)).write_bytes(b"chunks-sig")
        index_path(session_id).write_bytes(b"index")
        sig_path(index_path(session_id)).write_bytes(b"index-sig")
    return registry, upload


def test_local_snapshot_restore_is_exact(tmp_path, monkeypatch):
    session_id, _ = _local_session(tmp_path, monkeypatch)
    store = LocalArtifactStore()

    registry = registry_path(session_id)
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_bytes(b"registry")
    sig_path(registry).write_bytes(b"registry-sig")
    chunks = chunks_path(session_id)
    chunks.write_bytes(b"chunks")
    sig_path(chunks).write_bytes(b"chunks-sig")
    index = index_path(session_id)
    index.write_bytes(b"index")
    # index.sig deliberately does not exist.

    snapshot = store.snapshot_session(session_id, USER_A)
    assert set(snapshot) == {
        "documents.json",
        "documents.json.sig",
        "chunks.json",
        "chunks.json.sig",
        "index.faiss",
    }

    registry.write_bytes(b"mutated")
    sig_path(chunks).unlink()
    chunks.write_bytes(b"new chunks")
    sig_path(index).write_bytes(b"extra signature")

    store.restore_session(session_id, USER_A, snapshot)

    assert registry.read_bytes() == b"registry"
    assert sig_path(registry).read_bytes() == b"registry-sig"
    assert chunks.read_bytes() == b"chunks"
    assert sig_path(chunks).read_bytes() == b"chunks-sig"
    assert index.read_bytes() == b"index"
    assert not sig_path(index).exists(), "a key that did not exist pre-delete must be removed"


def test_local_restore_document_writes_the_upload(tmp_path, monkeypatch):
    session_id, document_id = _local_session(tmp_path, monkeypatch)
    store = LocalArtifactStore()
    upload = upload_path(session_id, document_id, "pdf")
    upload.parent.mkdir(parents=True, exist_ok=True)
    upload.unlink(missing_ok=True)

    store.restore_document(session_id, USER_A, document_id, "pdf", b"%PDF-restored")
    assert upload.read_bytes() == b"%PDF-restored"


def test_local_delete_document_removes_the_upload(tmp_path, monkeypatch):
    session_id, document_id = _local_session(tmp_path, monkeypatch)
    store = LocalArtifactStore()
    upload = upload_path(session_id, document_id, "pdf")
    upload.parent.mkdir(parents=True, exist_ok=True)
    upload.write_bytes(b"%PDF-fake")

    store.delete_document(session_id, USER_A, document_id, "pdf")
    assert not upload.exists()


def test_local_prepare_restore_deletion_is_exact_and_verified(tmp_path, monkeypatch):
    session_id, document_id = _local_session(tmp_path, monkeypatch)
    store = LocalArtifactStore()
    registry = registry_path(session_id)
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_bytes(b"registry")
    sig_path(registry).write_bytes(b"registry-sig")
    upload = upload_path(session_id, document_id, "pdf")
    upload.parent.mkdir(parents=True, exist_ok=True)
    upload.write_bytes(b"%PDF-original")
    # chunks.json / index.faiss deliberately do not exist.

    snapshot = store.prepare_deletion(session_id, USER_A, document_id, "pdf")
    assert set(snapshot.session) == {"documents.json", "documents.json.sig"}
    assert snapshot.upload_present and snapshot.upload == b"%PDF-original"

    registry.write_bytes(b"mutated")
    chunks_path(session_id).write_bytes(b"new chunks")
    sig_path(index_path(session_id)).write_bytes(b"extra signature")
    upload.write_bytes(b"%PDF-mutated")

    store.restore_deletion(session_id, USER_A, document_id, "pdf", snapshot)

    assert registry.read_bytes() == b"registry"
    assert sig_path(registry).read_bytes() == b"registry-sig"
    assert not chunks_path(session_id).exists()
    assert not index_path(session_id).exists()
    assert not sig_path(index_path(session_id)).exists()
    assert upload.read_bytes() == b"%PDF-original"
    store.verify_deletion(session_id, USER_A, document_id, "pdf", snapshot)

    registry.write_bytes(b"corrupted after restore")
    with pytest.raises(ArtifactConsistencyError):
        store.verify_deletion(session_id, USER_A, document_id, "pdf", snapshot)


def test_local_restore_deletion_removes_keys_that_were_absent(tmp_path, monkeypatch):
    session_id, document_id = _local_session(tmp_path, monkeypatch)
    store = LocalArtifactStore()
    snapshot = store.prepare_deletion(session_id, USER_A, document_id, "pdf")
    assert snapshot.session == {} and snapshot.upload_present is False

    registry_path(session_id).parent.mkdir(parents=True, exist_ok=True)
    registry_path(session_id).write_bytes(b"created later")
    upload = upload_path(session_id, document_id, "pdf")
    upload.parent.mkdir(parents=True, exist_ok=True)
    upload.write_bytes(b"%PDF-created-later")
    chunks_path(session_id).write_bytes(b"created later")

    store.restore_deletion(session_id, USER_A, document_id, "pdf", snapshot)

    assert not registry_path(session_id).exists()
    assert not upload_path(session_id, document_id, "pdf").exists()
    assert not chunks_path(session_id).exists()
    store.verify_deletion(session_id, USER_A, document_id, "pdf", snapshot)


def test_db_delete_failure_marks_scope_broken_and_does_not_resurrect(
    tmp_path, monkeypatch
):
    session_id, document_id = _local_session(tmp_path, monkeypatch)
    _write_local_doc(session_id, document_id)
    store = LocalArtifactStore()
    repo = MemoryDocumentRepository()
    repo.seed(
        DocumentRecord(
            document_id=document_id,
            session_id=session_id,
            user_id=USER_A,
            filename="a.pdf",
            file_type="pdf",
            size_bytes=9,
            object_key=object_key(USER_A, document_id, "upload.pdf"),
            status="ready",
            created_at="2026-01-01T00:00:00+00:00",
        )
    )

    async def boom(*args, **kwargs):
        raise RuntimeError("database is down")

    monkeypatch.setattr(repo, "delete", boom)

    with pytest.raises(AppError) as exc:
        asyncio.run(delete_owned_document(session_id, document_id, USER_A, repo, store))

    assert exc.value.status_code == 503
    assert exc.value.code == "SCOPE_INCONSISTENT"
    assert get_scope_gate(session_id).is_broken() is True
    assert asyncio.run(repo.get(session_id, document_id, USER_A)) is not None
    # The temporary fail-closed rule: artifact cleanup already happened and is NOT restored.
    assert _load_registry(session_id) == []
    assert not upload_path(session_id, document_id, "pdf").exists()


# --------------------------------------------------------------------------- Group B: C1 / DB confirmation


def _document_repo(session_id, document_id):
    repo = MemoryDocumentRepository()
    repo.seed(
        DocumentRecord(
            document_id=document_id,
            session_id=session_id,
            user_id=USER_A,
            filename="a.pdf",
            file_type="pdf",
            size_bytes=9,
            object_key=object_key(USER_A, document_id, "upload.pdf"),
            status="ready",
            created_at="2026-01-01T00:00:00+00:00",
        )
    )
    return repo


def test_db_delete_cancellation_marks_broken_and_never_restores(tmp_path, monkeypatch):
    session_id, document_id = _local_session(tmp_path, monkeypatch)
    _write_local_doc(session_id, document_id)
    store = LocalArtifactStore()
    repo = _document_repo(session_id, document_id)
    started, release = asyncio.Event(), asyncio.Event()
    original = repo.delete

    async def slow_delete(*args, **kwargs):
        started.set()
        await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(repo, "delete", slow_delete)

    async def scenario():
        task = asyncio.create_task(
            delete_owned_document(session_id, document_id, USER_A, repo, store)
        )
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # The shielded DB task must still finish on its own.
        release.set()
        for _ in range(100):
            if await repo.get(session_id, document_id, USER_A) is None:
                return
            await asyncio.sleep(0.01)
        raise AssertionError("the shielded DB delete did not finish")

    asyncio.run(scenario())

    gate = get_scope_gate(session_id)
    assert gate.is_broken() is True
    assert gate.has_writer is False
    # Artifacts were deleted before the DB attempt and must never be resurrected.
    assert _load_registry(session_id) == []
    assert not upload_path(session_id, document_id, "pdf").exists()


def test_db_lost_response_after_commit_is_confirmed_absent(tmp_path, monkeypatch):
    session_id, document_id = _local_session(tmp_path, monkeypatch)
    _write_local_doc(session_id, document_id)
    store = LocalArtifactStore()
    repo = _document_repo(session_id, document_id)
    original = repo.delete

    async def commit_then_lose_response(*args, **kwargs):
        await original(*args, **kwargs)
        raise ConnectionError("the response was lost after commit")

    monkeypatch.setattr(repo, "delete", commit_then_lose_response)

    assert (
        asyncio.run(delete_owned_document(session_id, document_id, USER_A, repo, store))
        == document_id
    )
    gate = get_scope_gate(session_id)
    assert gate.is_broken() is False
    assert gate.has_writer is False
    assert asyncio.run(repo.get(session_id, document_id, USER_A)) is None


def test_db_confirmation_failure_marks_broken(tmp_path, monkeypatch):
    session_id, document_id = _local_session(tmp_path, monkeypatch)
    _write_local_doc(session_id, document_id)
    store = LocalArtifactStore()
    repo = _document_repo(session_id, document_id)
    original_confirm = repo.confirm_row
    calls = 0

    async def failing_delete(*args, **kwargs):
        raise RuntimeError("database is down")

    async def confirm_once_then_timeout(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:  # the read-only preflight still succeeds
            return await original_confirm(*args, **kwargs)
        raise TimeoutError("lock timeout")

    monkeypatch.setattr(repo, "delete", failing_delete)
    monkeypatch.setattr(repo, "confirm_row", confirm_once_then_timeout)

    with pytest.raises(AppError) as exc:
        asyncio.run(delete_owned_document(session_id, document_id, USER_A, repo, store))

    assert exc.value.status_code == 503
    assert exc.value.code == "SCOPE_INCONSISTENT"
    assert get_scope_gate(session_id).is_broken() is True
    assert _load_registry(session_id) == []


def test_delete_returning_none_with_row_present_marks_broken(tmp_path, monkeypatch):
    session_id, document_id = _local_session(tmp_path, monkeypatch)
    _write_local_doc(session_id, document_id)
    store = LocalArtifactStore()
    repo = _document_repo(session_id, document_id)

    async def none_delete(*args, **kwargs):
        return None

    monkeypatch.setattr(repo, "delete", none_delete)

    with pytest.raises(AppError) as exc:
        asyncio.run(delete_owned_document(session_id, document_id, USER_A, repo, store))

    assert exc.value.status_code == 503
    assert exc.value.code == "SCOPE_INCONSISTENT"
    assert get_scope_gate(session_id).is_broken() is True


def test_delete_returning_none_after_removal_is_not_found_without_broken(
    tmp_path, monkeypatch
):
    session_id, document_id = _local_session(tmp_path, monkeypatch)
    _write_local_doc(session_id, document_id)
    store = LocalArtifactStore()
    repo = _document_repo(session_id, document_id)
    original = repo.delete

    async def remove_then_return_none(*args, **kwargs):
        await original(*args, **kwargs)
        return None

    monkeypatch.setattr(repo, "delete", remove_then_return_none)

    with pytest.raises(AppError) as exc:
        asyncio.run(delete_owned_document(session_id, document_id, USER_A, repo, store))

    assert exc.value.status_code == 404
    assert get_scope_gate(session_id).is_broken() is False
    assert asyncio.run(repo.get(session_id, document_id, USER_A)) is None


# --------------------------------------------------------------------------- Group B: deletion preflight


def _r2_seeded(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("INDEX_SIGNING_KEY", "k" * 48)
    get_settings.cache_clear()
    store, http = _store(tmp_path)
    key, path, registry, repo = _seed_r2_document(tmp_path, store, http)
    return store, http, key, path, registry, repo


def test_r2_preflight_missing_registry_fails_without_touching_cache(tmp_path, monkeypatch):
    store, http, key, _, registry, _ = _r2_seeded(tmp_path, monkeypatch)
    cached_registry = registry.read_bytes()
    http.objects.pop(session_object_key(USER_A, SESSION, "documents.json"))

    with pytest.raises(ArtifactConsistencyError):
        store.validate_deletion_target(SESSION, USER_A, DOCUMENT, "pdf", key)

    assert registry.read_bytes() == cached_registry
    assert session_object_key(USER_A, SESSION, "documents.json") not in http.objects


def test_r2_preflight_missing_registry_entry_fails(tmp_path, monkeypatch):
    store, http, _, _, _, _ = _r2_seeded(tmp_path, monkeypatch)
    other = str(uuid.uuid4())

    with pytest.raises(ArtifactConsistencyError):
        store.validate_deletion_target(
            SESSION, USER_A, other, "pdf", object_key(USER_A, other, "upload.pdf")
        )


def test_r2_preflight_file_type_mismatch_fails(tmp_path, monkeypatch):
    store, http, _, _, _, _ = _r2_seeded(tmp_path, monkeypatch)

    with pytest.raises(ArtifactConsistencyError):
        store.validate_deletion_target(
            SESSION, USER_A, DOCUMENT, "docx", object_key(USER_A, DOCUMENT, "upload.docx")
        )


def test_r2_preflight_object_key_mismatch_fails(tmp_path, monkeypatch):
    store, http, _, _, _, _ = _r2_seeded(tmp_path, monkeypatch)

    with pytest.raises(ArtifactConsistencyError):
        store.validate_deletion_target(
            SESSION, USER_A, DOCUMENT, "pdf", object_key(USER_A, DOCUMENT, "upload.docx")
        )


def test_r2_preflight_index_pair_must_be_complete(tmp_path, monkeypatch):
    store, http, key, _, _, _ = _r2_seeded(tmp_path, monkeypatch)
    http.objects[session_object_key(USER_A, SESSION, "chunks.json")] = b"chunks"

    with pytest.raises(ArtifactConsistencyError):
        store.validate_deletion_target(SESSION, USER_A, DOCUMENT, "pdf", key)


def test_r2_preflight_index_signatures_are_verified(tmp_path, monkeypatch):
    store, http, key, _, _, _ = _r2_seeded(tmp_path, monkeypatch)
    for label, data in (("chunks.json", b"chunks"), ("index.faiss", b"index")):
        http.objects[session_object_key(USER_A, SESSION, label)] = data
        http.objects[session_object_key(USER_A, SESSION, label + ".sig")] = b"bad-signature"

    with pytest.raises(ArtifactConsistencyError):
        store.validate_deletion_target(SESSION, USER_A, DOCUMENT, "pdf", key)


def test_r2_preflight_index_consistency_is_checked(tmp_path, monkeypatch):
    import faiss
    import numpy as np

    store, http, key, _, _, _ = _r2_seeded(tmp_path, monkeypatch)
    index = faiss.IndexIDMap2(faiss.IndexFlatIP(4))
    index.add_with_ids(np.zeros((1, 4), dtype=np.float32), np.array([0], dtype=np.int64))
    index_bytes = faiss.serialize_index(index).tobytes()
    chunks_bytes = json.dumps(
        {
            "version": 1,
            "session_id": SESSION,
            "dimension": 8,
            "embedding_model": "m",
            "next_id": 1,
            "chunks": [],
        }
    ).encode()
    for label, data in (("chunks.json", chunks_bytes), ("index.faiss", index_bytes)):
        http.objects[session_object_key(USER_A, SESSION, label)] = data
        http.objects[session_object_key(USER_A, SESSION, label + ".sig")] = (
            compute_signature(data).encode()
        )

    with pytest.raises(ArtifactConsistencyError):
        store.validate_deletion_target(SESSION, USER_A, DOCUMENT, "pdf", key)


def test_r2_preflight_allows_a_missing_upload(tmp_path, monkeypatch):
    store, http, key, _, _, _ = _r2_seeded(tmp_path, monkeypatch)
    http.objects.pop(key)

    store.validate_deletion_target(SESSION, USER_A, DOCUMENT, "pdf", key)


def test_preflight_failure_marks_scope_broken_without_any_mutation(tmp_path, monkeypatch):
    store, http, key, _, registry, repo = _r2_seeded(tmp_path, monkeypatch)
    cached_registry = registry.read_bytes()
    http.objects.pop(session_object_key(USER_A, SESSION, "documents.json"))
    expected_objects = dict(http.objects)

    with pytest.raises(AppError) as exc:
        asyncio.run(delete_owned_document(SESSION, DOCUMENT, USER_A, repo, store))

    assert exc.value.status_code == 503
    assert exc.value.code == "SCOPE_INCONSISTENT"
    assert get_scope_gate(SESSION).is_broken() is True
    assert registry.read_bytes() == cached_registry
    assert http.objects == expected_objects


def test_local_preflight_missing_registry_fails_closed(tmp_path, monkeypatch):
    session_id, document_id = _local_session(tmp_path, monkeypatch)
    store = LocalArtifactStore()

    with pytest.raises(ArtifactConsistencyError):
        store.validate_deletion_target(
            session_id,
            USER_A,
            document_id,
            "pdf",
            object_key(USER_A, document_id, "upload.pdf"),
        )


def test_local_preflight_allows_a_missing_upload(tmp_path, monkeypatch):
    session_id, document_id = _local_session(tmp_path, monkeypatch)
    _write_local_doc(session_id, document_id)
    upload_path(session_id, document_id, "pdf").unlink()
    store = LocalArtifactStore()

    store.validate_deletion_target(
        session_id, USER_A, document_id, "pdf", object_key(USER_A, document_id, "upload.pdf")
    )


# --------------------------------------------------------------------------- Batch 2 Group 2
def _seed_all_artifacts(tmp_path, monkeypatch, *, session_id=SESSION, document_id=DOCUMENT):
    """Seed registry + chunks + index (all signed) locally and persist everything.

    Returns (store, http, upload_key). Durable objects afterwards: the six session
    labels (3 artifacts + 3 signatures) plus the upload.
    """
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("INDEX_SIGNING_KEY", "k" * 48)
    get_settings.cache_clear()
    store, http = _store(tmp_path)
    key, _path, _registry, _repo = _seed_r2_document(
        tmp_path, store, http, session_id=session_id, document_id=document_id
    )
    write_signed(chunks_path(session_id), b'{"chunks": [{"text": "alpha"}]}')
    write_signed(index_path(session_id), b"fake-faiss-index-bytes")
    store.persist_session(session_id, USER_A)
    return store, http, key


def _wipe_local_cache(session_id):
    for path in session_dir(session_id).rglob("*"):
        if path.is_file():
            path.unlink()


def _local_label_path(session_id, label):
    path = {
        "documents.json": registry_path(session_id),
        "chunks.json": chunks_path(session_id),
        "index.faiss": index_path(session_id),
    }[label.replace(".sig", "")]
    return sig_path(path) if label.endswith(".sig") else path


def test_persist_session_writes_all_signed_artifacts_and_upload(tmp_path, monkeypatch):
    """Task 6: registry, chunks and index are persisted WITH their signature files,
    byte-identical to the signed local files, plus the upload object."""
    _store_obj, http, upload_key = _seed_all_artifacts(tmp_path, monkeypatch)

    for label in SESSION_ARTIFACT_LABELS:
        durable_key = session_object_key(USER_A, SESSION, label)
        assert durable_key in http.objects, label
        assert http.objects[durable_key] == _local_label_path(SESSION, label).read_bytes(), label
    assert http.objects[upload_key] == b"%PDF-fake"

    # The persisted signatures are the real HMAC signatures of the persisted bytes.
    for name in SESSION_ARTIFACTS:
        data_key = session_object_key(USER_A, SESSION, name)
        sig_key = session_object_key(USER_A, SESSION, name + ".sig")
        assert http.objects[sig_key].decode() == compute_signature(http.objects[data_key])


def test_fresh_store_rehydrates_session_from_durable_after_cache_wipe(tmp_path, monkeypatch):
    """Task 7: a brand-new store + client reconstructs the session from fake durable
    storage once every local cache file has been removed."""
    _store_obj, http, upload_key = _seed_all_artifacts(tmp_path, monkeypatch)
    durable_before = dict(http.objects)

    _wipe_local_cache(SESSION)
    assert not registry_path(SESSION).exists()
    assert not upload_path(SESSION, DOCUMENT, "pdf").exists()

    fresh_store, _same_http = _store(tmp_path, http)
    fresh_store.ensure_session(SESSION, USER_A)

    for label in SESSION_ARTIFACT_LABELS:
        local_path = _local_label_path(SESSION, label)
        expected = durable_before[session_object_key(USER_A, SESSION, label)]
        assert local_path.read_bytes() == expected, label
        assert hashlib.sha256(local_path.read_bytes()).hexdigest() == hashlib.sha256(expected).hexdigest()
    assert upload_path(SESSION, DOCUMENT, "pdf").read_bytes() == b"%PDF-fake"
    assert [doc.document_id for doc in _load_registry(SESSION)] == [DOCUMENT]
    assert upload_key in durable_before


def test_rehydration_rejects_tampered_registry_signature(tmp_path, monkeypatch):
    """Task 8: durable registry bytes that no longer match their signature are
    rejected during rehydration -- never silently served as an empty/partial list."""
    # Fresh IDs: scope gates are process-local and an earlier test in this file
    # deliberately breaks the gate for the shared SESSION constant.
    session_id, document_id = str(uuid.uuid4()), str(uuid.uuid4())
    _store_obj, http, _key = _seed_all_artifacts(
        tmp_path, monkeypatch, session_id=session_id, document_id=document_id
    )
    registry_key = session_object_key(USER_A, session_id, "documents.json")
    http.objects[registry_key] = b'{"version": 1, "documents": []}'  # old .sig kept
    _wipe_local_cache(session_id)

    fresh_store, _ = _store(tmp_path, http)
    with pytest.raises(AppError) as exc:
        fresh_store.ensure_session(session_id, USER_A)
    assert exc.value.code == "INDEX_INTEGRITY_FAILED"

    with pytest.raises(AppError) as exc2:
        document_service.list_documents(session_id, user_id=USER_A, artifact_store=fresh_store)
    assert exc2.value.code == "INDEX_INTEGRITY_FAILED"


def test_rehydration_rejects_registry_transplanted_from_another_session(tmp_path, monkeypatch):
    """Task 8 (mismatched signed artifact): a validly-signed registry belonging to a
    DIFFERENT session must not be accepted under this session's keys on rehydration."""
    _store_obj, http, _key = _seed_all_artifacts(tmp_path, monkeypatch)
    other_session = str(uuid.uuid4())
    other_doc = str(uuid.uuid4())
    _save_registry(
        other_session,
        [
            DocumentOut(
                document_id=other_doc,
                filename="other.pdf",
                file_type="pdf",
                size_bytes=9,
                status=DocumentStatus.READY,
                created_at="2026-01-01T00:00:00+00:00",
                updated_at="2026-01-01T00:00:00+00:00",
            )
        ],
    )
    _store_obj.persist_session(other_session, USER_A)
    for label in ("documents.json", "documents.json.sig"):
        http.objects[session_object_key(USER_A, SESSION, label)] = http.objects[
            session_object_key(USER_A, other_session, label)
        ]
    _wipe_local_cache(SESSION)

    fresh_store, _ = _store(tmp_path, http)
    with pytest.raises(AppError) as exc:
        fresh_store.ensure_session(SESSION, USER_A)
    assert exc.value.code == "INDEX_INTEGRITY_FAILED"


def test_partial_persist_session_failure_raises_and_next_persist_recovers(tmp_path, monkeypatch):
    """Task 9: a failure mid persist_session (chunks PUT) raises -- no false success --
    leaves earlier objects in place and local files intact, and a retry completes."""
    store, http, _key = _seed_all_artifacts(tmp_path, monkeypatch)
    http.objects.clear()  # start the failing persist from an empty durable store
    local_before = {
        label: _local_label_path(SESSION, label).read_bytes()
        for label in ("documents.json", "chunks.json", "index.faiss")
    }

    http.fail_methods[("PUT", session_object_key(USER_A, SESSION, "chunks.json"))] = 500
    with pytest.raises(ObjectStoreError):
        store.persist_session(SESSION, USER_A)

    # documents.json (+sig) were written before the failure; the rest were not.
    assert session_object_key(USER_A, SESSION, "documents.json") in http.objects
    assert session_object_key(USER_A, SESSION, "chunks.json") not in http.objects
    assert session_object_key(USER_A, SESSION, "index.faiss") not in http.objects
    # Local signed artifacts are untouched by the durable failure.
    for label, data in local_before.items():
        assert _local_label_path(SESSION, label).read_bytes() == data

    # One-shot failure is spent: retrying the whole persist now completes all six.
    store.persist_session(SESSION, USER_A)
    for label in SESSION_ARTIFACT_LABELS:
        assert session_object_key(USER_A, SESSION, label) in http.objects, label


def test_persist_document_failure_raises_and_keeps_local_upload(tmp_path, monkeypatch):
    """Task 9: a failed upload PUT raises, stores nothing durable, keeps the local
    file, and a retry succeeds."""
    store, http, _key = _seed_all_artifacts(tmp_path, monkeypatch)
    upload_key = object_key(USER_A, DOCUMENT, "upload.pdf")
    http.objects.pop(upload_key)
    http.fail_methods[("PUT", upload_key)] = 500

    with pytest.raises(ObjectStoreError):
        store.persist_document(SESSION, USER_A, DOCUMENT, "pdf")
    assert upload_key not in http.objects
    assert upload_path(SESSION, DOCUMENT, "pdf").read_bytes() == b"%PDF-fake"

    store.persist_document(SESSION, USER_A, DOCUMENT, "pdf")  # one-shot failure spent
    assert http.objects[upload_key] == b"%PDF-fake"


def test_object_store_error_classification_and_retry_limits(tmp_path, monkeypatch):
    """Task 10: auth/server/throttle statuses classify to ObjectStoreError with the
    status preserved; only retryable statuses retry, exactly up to the attempt cap;
    PUT is never retried; missing GET is ObjectNotFound."""
    monkeypatch.setattr("app.storage.r2.time.sleep", lambda _seconds: None)
    store, http = _store(tmp_path)
    client = store._client
    key = object_key(USER_A, DOCUMENT, "upload.pdf")

    for status, expected_get_attempts in ((401, 1), (403, 1), (429, 3), (500, 3)):
        http.calls.clear()
        http.fail_always[("GET", key)] = status
        with pytest.raises(ObjectStoreError) as exc:
            client.get(key)
        assert exc.value.status_code == status
        assert not isinstance(exc.value, ObjectNotFound)
        assert len([c for c in http.calls if c[0] == "GET"]) == expected_get_attempts, status
        del http.fail_always[("GET", key)]

    with pytest.raises(ObjectNotFound) as exc404:
        client.get(key)
    assert exc404.value.status_code == 404

    http.calls.clear()
    http.fail_always[("PUT", key)] = 429
    with pytest.raises(ObjectStoreError) as put_exc:
        client.put(key, b"data")
    assert put_exc.value.status_code == 429
    assert len([c for c in http.calls if c[0] == "PUT"]) == 1  # PUT is not retried
    del http.fail_always[("PUT", key)]


def test_network_failures_use_bounded_retries_and_generic_message(tmp_path, monkeypatch):
    """Task 10: transport errors surface as one generic message after a bounded
    number of attempts (GET/DELETE retried, PUT single-attempt)."""
    import httpx

    monkeypatch.setattr("app.storage.r2.time.sleep", lambda _seconds: None)
    store, http = _store(tmp_path)
    client = store._client
    key = object_key(USER_A, DOCUMENT, "upload.pdf")
    attempts = {"GET": 0, "PUT": 0, "DELETE": 0}

    def boom(method, *args, **kwargs):
        attempts[method] += 1
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(http, "request", boom)

    with pytest.raises(ObjectStoreError) as get_exc:
        client.get(key)
    assert str(get_exc.value) == "The object store could not be reached."
    assert attempts["GET"] == 3

    with pytest.raises(ObjectStoreError) as put_exc:
        client.put(key, b"data")
    assert str(put_exc.value) == "The object store could not be reached."
    assert attempts["PUT"] == 1


def test_error_response_body_never_enters_exception_or_logs(tmp_path, caplog):
    """Task 10: a provider error body (which may echo request details) is never
    surfaced in the exception or the logs; only the status class is kept."""
    import httpx

    def handler(_request):
        return httpx.Response(403, content=b"RAW-BODY-SENTINEL-DO-NOT-LEAK")

    settings = _filebase_settings(tmp_path)
    client = R2Client(settings, httpx.Client(transport=httpx.MockTransport(handler)))
    key = object_key(USER_A, DOCUMENT, "upload.pdf")

    with caplog.at_level(logging.WARNING, logger="documind"):
        with pytest.raises(ObjectStoreError) as exc:
            client.get(key)
    assert exc.value.status_code == 403
    assert "RAW-BODY-SENTINEL-DO-NOT-LEAK" not in str(exc.value)
    assert "RAW-BODY-SENTINEL-DO-NOT-LEAK" not in caplog.text
