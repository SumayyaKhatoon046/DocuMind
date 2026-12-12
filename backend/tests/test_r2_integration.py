"""S3-compatible object-store integration tests (Cloudflare R2 or Filebase).

Two layers live here:

* **Offline tests** (always run): the same put/get/delete flows driven through a fake
  in-memory HTTP transport, so the full suite exercises the integration shape — unique
  synthetic keys, tracked cleanup, fresh-client download, SHA-256 verification,
  idempotent delete — with no network and no credentials.
* **Live test** (opt-in only): runs only when ``RUN_OBJECT_STORE_INTEGRATION=1`` AND the
  ``R2_*`` environment variables are present. It is skipped by default (including in CI)
  and never contacts a provider automatically. It uploads, reads and deletes uniquely
  named objects and never logs secrets or payloads.

Offline tests never touch ``backend/.env`` (the test harness disables the dotenv source);
credentials for the live test come from real environment variables only.
"""
import hashlib
import os
import uuid
from collections.abc import Mapping
from urllib.parse import unquote

import httpx
import pytest

from app.config import Settings
from app.storage.keys import object_key
from app.storage.r2 import ObjectNotFound, ObjectStoreError, R2Client

# --------------------------------------------------------------------------- live gate
REQUIRED = ["R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET"]


def live_skip_reason(environ: Mapping[str, str]) -> str | None:
    """Why the live test must skip for this environment, or None when it may run.

    Pure function of the given mapping (no client construction, no network): the gate
    is exact-match only -- ``RUN_OBJECT_STORE_INTEGRATION`` must be precisely ``"1"``;
    unset, empty, whitespace-padded or any other value (``true``, ``yes``, ``0`` …)
    stays skipped. Credentials that are present but blank/whitespace-only count as
    missing. The returned reason names variables only, never values.
    """
    if environ.get("RUN_OBJECT_STORE_INTEGRATION") != "1":
        return "Set RUN_OBJECT_STORE_INTEGRATION=1 to enable the live object-store test"
    missing = [name for name in REQUIRED if not (environ.get(name) or "").strip()]
    if not (environ.get("R2_ENDPOINT") or "").strip() and not (
        environ.get("R2_ACCOUNT_ID") or ""
    ).strip():
        missing.append("R2_ENDPOINT or R2_ACCOUNT_ID")
    if missing:
        return f"Missing object-store credentials: {', '.join(missing)}"
    return None


_live_skip_reason = live_skip_reason(os.environ)
live_only = pytest.mark.skipif(_live_skip_reason is not None, reason=_live_skip_reason or "")


def _live_settings() -> Settings:
    return Settings(
        storage_backend="r2",
        r2_account_id=os.environ.get("R2_ACCOUNT_ID", ""),
        r2_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
        r2_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
        r2_bucket=os.environ["R2_BUCKET"],
        r2_endpoint=os.environ.get("R2_ENDPOINT", ""),
        r2_region=os.environ.get("R2_REGION", "auto"),
    )


# --------------------------------------------------------------------------- offline fake
class _FakeObjectStoreTransport:
    """In-memory S3-shaped transport: bucket is the first path segment, rest is the key."""

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.calls: list[tuple[str, str]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.path).lstrip("/")
        _bucket, _, key = path.partition("/")
        self.calls.append((request.method, key))
        if request.method == "PUT":
            self.objects[key] = request.read()
            return httpx.Response(200)
        if request.method == "GET":
            if key not in self.objects:
                return httpx.Response(404, content=b"")
            return httpx.Response(200, content=self.objects[key])
        if request.method == "DELETE":
            self.objects.pop(key, None)
            return httpx.Response(204)
        raise AssertionError(f"unexpected method {request.method}")


def _offline_settings() -> Settings:
    return Settings(
        _env_file=None,
        storage_backend="r2",
        r2_account_id="",  # explicit Filebase endpoint: no account ID required
        r2_endpoint="https://s3.filebase.io",
        r2_region="auto",
        r2_bucket="documind-artifacts",
        r2_access_key_id="test-access-not-real",
        r2_secret_access_key="test-secret-not-real",
    )


def _fake_client(transport: _FakeObjectStoreTransport) -> R2Client:
    """A brand-new client (fresh HTTP client each call) over the shared fake store."""
    return R2Client(
        _offline_settings(),
        client=httpx.Client(transport=httpx.MockTransport(transport.handler)),
    )


def _unique_key() -> str:
    return object_key(str(uuid.uuid4()), str(uuid.uuid4()), "upload.pdf")


# --------------------------------------------------------------------------- offline tests
def test_offline_put_then_fresh_client_download_matches_sha256():
    transport = _FakeObjectStoreTransport()
    key = _unique_key()
    payload = b"%PDF-1.4\n% offline-integration-test\n"
    created: list[str] = []
    try:
        _fake_client(transport).put(key, payload)
        created.append(key)

        downloaded = _fake_client(transport).get(key)  # fresh client, same store
        assert downloaded == payload
        expected_digest = hashlib.sha256(payload).hexdigest()
        assert hashlib.sha256(downloaded).hexdigest() == expected_digest
    finally:
        for created_key in created:
            _fake_client(transport).delete(created_key)
    assert transport.objects == {}


def test_offline_delete_is_idempotent_and_get_after_delete_is_not_found():
    transport = _FakeObjectStoreTransport()
    client = _fake_client(transport)
    key = _unique_key()
    created: list[str] = []
    try:
        client.put(key, b"delete-me")
        created.append(key)
        assert client.get(key) == b"delete-me"

        client.delete(key)
        with pytest.raises(ObjectNotFound):
            client.get(key)

        # Deleting an already-missing object is success (desired state reached).
        client.delete(key)
    finally:
        for created_key in created:
            client.delete(created_key)
    assert transport.objects == {}


def test_offline_cleanup_runs_even_when_an_assertion_fails():
    transport = _FakeObjectStoreTransport()
    client = _fake_client(transport)
    key = _unique_key()
    created: list[str] = []
    with pytest.raises(AssertionError):
        try:
            client.put(key, b"cleanup-probe")
            created.append(key)
            assert client.get(key) != b"cleanup-probe"  # deliberately wrong expectation
        finally:
            for created_key in created:
                client.delete(created_key)
    with pytest.raises(ObjectNotFound):
        client.get(key)
    assert transport.objects == {}


def test_offline_clients_always_use_mock_transport():
    """No-network guarantee: every offline client is wired to httpx.MockTransport,
    which intercepts all requests in-process -- there is no fall-through path to a
    real socket, and an unexpected method fails in the handler instead."""
    transport = _FakeObjectStoreTransport()
    client = _fake_client(transport)
    assert isinstance(client._client._transport, httpx.MockTransport)

    key = _unique_key()
    url = client._url(key)
    with pytest.raises(AssertionError, match="unexpected method"):
        client._client.request("HEAD", url)


def test_cleanup_delete_failure_is_reported_without_leaking(monkeypatch):
    """Cleanup robustness: when the DELETE in a finally-cleanup fails, the failure
    surfaces as a generic ObjectStoreError (status kept, no payload/secret in the
    message) and the object remaining in the store is visible -- never a silent
    success pretending cleanup happened."""
    monkeypatch.setattr("app.storage.r2.time.sleep", lambda _seconds: None)
    objects: dict[str, bytes] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.lstrip("/")
        _bucket, _, key = path.partition("/")
        if request.method == "PUT":
            objects[key] = request.read()
            return httpx.Response(200)
        if request.method == "DELETE":
            return httpx.Response(500, content=b"delete-failed-sentinel")
        return httpx.Response(404)

    client = R2Client(
        _offline_settings(),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    key = _unique_key()
    payload = b"cleanup-failure-probe"
    client.put(key, payload)
    with pytest.raises(ObjectStoreError) as exc:
        client.delete(key)
    assert exc.value.status_code == 500
    assert "cleanup-failure-probe" not in str(exc.value)
    assert "delete-failed-sentinel" not in str(exc.value)
    assert "test-secret-not-real" not in str(exc.value)
    assert objects.get(key) == payload  # still there: failure was reported, not hidden


# --------------------------------------------------------------------------- gate regression tests
_COMPLETE_ENV = {
    "RUN_OBJECT_STORE_INTEGRATION": "1",
    "R2_ACCESS_KEY_ID": "test-access-not-real",
    "R2_SECRET_ACCESS_KEY": "test-secret-not-real",
    "R2_BUCKET": "documind-artifacts",
    "R2_ENDPOINT": "https://s3.filebase.io",
}


@pytest.mark.parametrize(
    "value", [None, "", "0", "true", "yes", "TRUE", "2", " 1", "1 ", "one"]
)
def test_live_gate_rejects_unset_empty_and_unexpected_values(value):
    env = dict(_COMPLETE_ENV)
    if value is None:
        env.pop("RUN_OBJECT_STORE_INTEGRATION")
    else:
        env["RUN_OBJECT_STORE_INTEGRATION"] = value
    reason = live_skip_reason(env)
    assert reason is not None
    assert "RUN_OBJECT_STORE_INTEGRATION=1" in reason


def test_live_gate_passes_only_on_exact_opt_in_with_all_credentials():
    assert live_skip_reason(dict(_COMPLETE_ENV)) is None
    # Account-ID-only environments (Cloudflare derivation) also satisfy the gate.
    env = dict(_COMPLETE_ENV, R2_ENDPOINT="", R2_ACCOUNT_ID="acc-123")
    assert live_skip_reason(env) is None


def test_live_gate_missing_or_blank_credentials_skip_with_names_only():
    for name in REQUIRED:
        env = dict(_COMPLETE_ENV)
        del env[name]
        reason = live_skip_reason(env)
        assert reason is not None and name in reason
        blank = dict(_COMPLETE_ENV, **{name: "   "})
        assert name in (live_skip_reason(blank) or "")
    env = dict(_COMPLETE_ENV, R2_ENDPOINT="", R2_ACCOUNT_ID="")
    reason = live_skip_reason(env)
    assert reason is not None and "R2_ENDPOINT or R2_ACCOUNT_ID" in reason


def test_live_gate_missing_credentials_fail_before_any_client_use(monkeypatch):
    """With the opt-in set but credentials absent, the gate reports the skip reason
    from names alone -- `_live_settings` (which dereferences the vars) is unreachable
    through the gated test because pytest skips it on this reason."""
    monkeypatch.setenv("RUN_OBJECT_STORE_INTEGRATION", "1")
    for name in [*REQUIRED, "R2_ENDPOINT", "R2_ACCOUNT_ID"]:
        monkeypatch.delenv(name, raising=False)
    reason = live_skip_reason(os.environ)
    assert reason is not None
    assert "Missing object-store credentials" in reason


# --------------------------------------------------------------------------- live test (opt-in)
@live_only
def test_real_object_store_put_get_delete_roundtrip():
    settings = _live_settings()
    client = R2Client(settings)
    key = object_key(str(uuid.uuid4()), str(uuid.uuid4()), "upload.pdf")
    payload = b"%PDF-1.4\n% integration-test\n"
    created: list[str] = []
    try:
        created.append(key)  # tracked before PUT so cleanup covers partial failures
        client.put(key, payload)

        downloaded = R2Client(settings).get(key)  # fresh client proves durability
        assert downloaded == payload
        assert hashlib.sha256(downloaded).hexdigest() == hashlib.sha256(payload).hexdigest()
    finally:
        for created_key in created:
            client.delete(created_key)
    with pytest.raises(ObjectNotFound):
        client.get(key)
