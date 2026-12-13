"""Regression tests for Batch 1 Group A (Tasks 1-5)."""
import asyncio
import threading
import time
from uuid import uuid4

import pytest

from app.errors import AppError
from app.security.rate_limit import RateLimiter
from app.services import documents as document_service
from app.services.document_repo import DocumentRecord, MemoryDocumentRepository


def _csrf_headers(client):
    if not client.cookies.get("documind_csrf"):
        client.get("/auth/csrf")
    return {"X-CSRF-Token": client.cookies.get("documind_csrf")}


def _bootstrap(client, email: str, password: str = "CorrectHorseBatteryStaple42"):
    headers = _csrf_headers(client)
    r = client.post("/auth/signup", headers=headers, json={"email": email, "password": password})
    assert r.status_code == 201, r.text
    token = client.app.state.email_sender.verification_tokens[-1][1]
    assert client.post("/auth/verify-email", headers=headers, json={"token": token}).status_code == 200
    login = client.post("/auth/login", headers=headers, json={"email": email, "password": password})
    assert login.status_code == 200, login.text
    return login.json()


class _FakeEmailSender:
    def __init__(self):
        self.verification_tokens = []

    def send_verification(self, email, token, settings):
        self.verification_tokens.append((email, token))
        return True

    def send_password_reset(self, email, token, settings):
        return True


def test_task1_session_id_rotation_hits_peer_ip_limit_before_global(make_api):
    client = make_api(
        JWT_SECRET="jwt-test-secret-" + "j" * 48,
        AUTH_IP_RATE_LIMIT_PER_MINUTE=10,
        AUTH_PEER_IP_RATE_LIMIT_PER_MINUTE=3,
        AUTH_EMAIL_RATE_LIMIT_PER_MINUTE=100,
        AUTH_GLOBAL_RATE_LIMIT_PER_MINUTE=50,
    )
    client.app.state.email_sender = _FakeEmailSender()
    csrf = _csrf_headers(client)["X-CSRF-Token"]
    for idx in range(3):
        r = client.post(
            "/auth/signup",
            headers={"X-CSRF-Token": csrf, "X-Session-ID": str(uuid4())},
            json={"email": f"rot-{idx}@example.com", "password": "CorrectHorseBatteryStaple42"},
        )
        assert r.status_code == 201, r.text
    # 4th request with a fresh X-Session-ID from the same IP is blocked by peer-IP limiter.
    r = client.post(
        "/auth/signup",
        headers={"X-CSRF-Token": csrf, "X-Session-ID": str(uuid4())},
        json={"email": "rot-3@example.com", "password": "CorrectHorseBatteryStaple42"},
    )
    assert r.status_code == 429 and r.json()["error"]["code"] == "RATE_LIMITED"


def test_task2_chat_rate_limit_is_shared_across_user_sessions(make_api):
    client = make_api(
        JWT_SECRET="jwt-test-secret-" + "j" * 48,
        CHAT_RATE_LIMIT_PER_MINUTE=1,
        GLOBAL_AI_RATE_LIMIT_PER_MINUTE=100,
    )
    client.app.state.email_sender = _FakeEmailSender()
    email = "multi-session-limit@example.com"
    s1 = _bootstrap(client, email)
    s2 = _bootstrap(client, email) if False else None
    # Login again for a second session of the same user.
    csrf = _csrf_headers(client)["X-CSRF-Token"]
    login2 = client.post(
        "/auth/login",
        headers={"X-CSRF-Token": csrf},
        json={"email": email, "password": "CorrectHorseBatteryStaple42"},
    )
    assert login2.status_code == 200
    s2 = login2.json()

    r1 = client.post(
        "/chat",
        headers={"Authorization": f"Bearer {s1['access_token']}", "X-Session-ID": s1["session_id"]},
        json={"question": "hello"},
    )
    assert r1.status_code == 409  # NO_DOCUMENTS, but consumed 1 chat slot

    r2 = client.post(
        "/chat",
        headers={"Authorization": f"Bearer {s2['access_token']}", "X-Session-ID": s2["session_id"]},
        json={"question": "hello again"},
    )
    assert r2.status_code == 429 and r2.json()["error"]["code"] == "RATE_LIMITED"


def test_task3_processing_concurrency_is_bounded(monkeypatch):
    monkeypatch.setenv("MAX_CONCURRENT_PROCESSING_JOBS", "2")
    from app.config import get_settings

    get_settings.cache_clear()
    try:
        active = 0
        max_seen = 0
        lock = threading.Lock()

        def fake_update(session_id, document_id, **fields):
            nonlocal active, max_seen
            with lock:
                active += 1
                max_seen = max(max_seen, active)
            time.sleep(0.05)
            with lock:
                active -= 1
            return None

        monkeypatch.setattr(document_service, "_update", fake_update)

        async def run_all():
            await asyncio.gather(
                *(
                    document_service.process_document(str(uuid4()), str(uuid4()))
                    for _ in range(5)
                )
            )

        asyncio.run(run_all())
        assert max_seen <= 2
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize(
    "path",
    [
        "/auth/change-password",
        "/auth/account/delete",
        "/auth/sessions/revoke-others",
        f"/auth/sessions/{uuid4()}/revoke",
    ],
)
def test_task4_new_auth_routes_enforce_16kb_body_limit_and_nostore(make_api, path):
    client = make_api(JWT_SECRET="jwt-test-secret-" + "j" * 48)
    csrf = _csrf_headers(client)["X-CSRF-Token"]
    oversized = '{"current_password": "' + ("a" * 20_000) + '"}'
    r = client.post(
        path,
        headers={"X-CSRF-Token": csrf, "Content-Type": "application/json"},
        content=oversized,
    )
    assert r.status_code == 413
    assert r.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"
    assert r.headers.get("cache-control") == "no-store"


def test_task5_memory_document_repo_update_status():
    repo = MemoryDocumentRepository()
    sid, uid, did = str(uuid4()), str(uuid4()), str(uuid4())
    rec = DocumentRecord(
        document_id=did,
        session_id=sid,
        user_id=uid,
        filename="a.pdf",
        file_type="pdf",
        size_bytes=100,
        object_key=f"{uid}/{did}/upload.pdf",
        status="uploaded",
        created_at="2026-12-10T00:00:00+00:00",
    )

    async def run():
        await repo.create(rec)
        await repo.update_status(
            sid, did, uid, status="ready", chunk_count=4, updated_at="2026-12-10T00:01:00+00:00"
        )
        got = await repo.get(sid, did, uid)
        assert got is not None and got.status == "ready"

    asyncio.run(run())


def test_retry_after_header_on_limiter_rejection():
    limiter = RateLimiter(2, 60)
    limiter.check("k")
    limiter.check("k")  # admitted requests raise nothing (no rejection header path)
    with pytest.raises(AppError) as excinfo:
        limiter.check("k")
    err = excinfo.value
    assert err.status_code == 429
    assert err.code == "RATE_LIMITED"
    assert err.headers is not None
    retry_after = int(err.headers["Retry-After"])
    assert 1 <= retry_after <= 60


def test_retry_after_calculated_from_oldest_hit(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr("app.security.rate_limit.time.monotonic", lambda: clock[0])
    limiter = RateLimiter(2, 60)
    limiter.check("k")
    limiter.check("k")
    clock[0] = 130.0
    with pytest.raises(AppError) as excinfo:
        limiter.check("k")
    assert excinfo.value.headers == {"Retry-After": "30"}


def test_app_error_headers_backward_compatible():
    plain = AppError(400, "X", "m")
    assert plain.headers is None
    assert (plain.status_code, plain.code, plain.message) == (400, "X", "m")
    carried = AppError(429, "RATE_LIMITED", "slow down", headers={"Retry-After": "30"})
    assert carried.headers == {"Retry-After": "30"}


def test_http_429_includes_retry_after_and_unchanged_body(make_api):
    client = make_api(
        JWT_SECRET="jwt-test-secret-" + "j" * 48,
        AUTH_IP_RATE_LIMIT_PER_MINUTE=10,
        AUTH_PEER_IP_RATE_LIMIT_PER_MINUTE=2,
        AUTH_EMAIL_RATE_LIMIT_PER_MINUTE=100,
        AUTH_GLOBAL_RATE_LIMIT_PER_MINUTE=50,
    )
    client.app.state.email_sender = _FakeEmailSender()
    csrf = _csrf_headers(client)["X-CSRF-Token"]
    ok = None
    for idx in range(2):
        ok = client.post(
            "/auth/signup",
            headers={"X-CSRF-Token": csrf, "X-Session-ID": str(uuid4())},
            json={"email": f"ra-{idx}@example.com", "password": "CorrectHorseBatteryStaple42"},
        )
        assert ok.status_code == 201, ok.text
    assert "retry-after" not in ok.headers  # successful responses are unaffected
    r = client.post(
        "/auth/signup",
        headers={"X-CSRF-Token": csrf, "X-Session-ID": str(uuid4())},
        json={"email": "ra-2@example.com", "password": "CorrectHorseBatteryStaple42"},
    )
    assert r.status_code == 429
    assert r.json()["error"]["code"] == "RATE_LIMITED"
    retry_after = int(r.headers["retry-after"])
    assert 1 <= retry_after <= 60
    # Ordinary errors without custom headers gain no Retry-After.
    plain = client.get("/documents")
    assert plain.status_code == 400
    assert "retry-after" not in plain.headers
