"""Regression tests for Batch 1 Group C (Tasks 7, 11, 12, 13, 14).

All external effects are faked: the HIBP range fetch is monkeypatched, TOTP codes are
computed locally from the enrolment secret, and the object store is an in-memory fake.
"""
import hashlib
import logging
import time

import httpx
import pytest

from app.auth import totp as totp_module
from app.auth.backoff import LoginBackoff
from app.auth.breached import is_breached_in_range
from app.config import Settings, get_settings
from app.errors import AppError
from app.security.audit import audit_event

PASSWORD = "CorrectHorseBatteryStaple42"
JWT = "jwt-test-secret-" + "j" * 48


class _FakeEmailSender:
    def __init__(self):
        self.verification_tokens = []
        self.reset_tokens = []

    def send_verification(self, email, token, settings):
        self.verification_tokens.append((email, token))
        return True

    def send_password_reset(self, email, token, settings):
        self.reset_tokens.append((email, token))
        return True


def _csrf_headers(client):
    if not client.cookies.get("documind_csrf"):
        client.get("/auth/csrf")
    return {"X-CSRF-Token": client.cookies.get("documind_csrf")}


def _bootstrap(client, email, password=PASSWORD):
    headers = _csrf_headers(client)
    r = client.post("/auth/signup", headers=headers, json={"email": email, "password": password})
    assert r.status_code == 201, r.text
    token = client.app.state.email_sender.verification_tokens[-1][1]
    assert client.post("/auth/verify-email", headers=headers, json={"token": token}).status_code == 200
    login = client.post("/auth/login", headers=headers, json={"email": email, "password": password})
    assert login.status_code == 200, login.text
    return login.json()


def _auth_headers(client, session):
    return {
        **_csrf_headers(client),
        "Authorization": f"Bearer {session['access_token']}",
        "X-Session-ID": session["session_id"],
    }


def _sha1_suffix(password: str) -> str:
    return hashlib.sha1(password.encode("utf-8")).hexdigest().upper()[5:]


def _breached_range(password: str, count: int = 42) -> str:
    return f"{_sha1_suffix(password)}:{count}\n{'0' * 35}:1\n"


# --------------------------------------------------------------------------- Task 11: audit
def test_audit_event_sanitizes_log_injection(caplog):
    with caplog.at_level(logging.INFO, logger="documind.security"):
        audit_event("login\nSECURITY_AUDIT event=forged", "success", actor_id="x\ny")
    lines = [line for line in caplog.text.splitlines() if "SECURITY_AUDIT" in line]
    assert len(lines) == 1
    assert "event=forged" not in lines[0].split("reason=")[0].replace("event=login", "")


def test_login_success_and_failure_write_structured_audit_without_secrets(make_api, caplog):
    client = make_api(JWT_SECRET=JWT)
    client.app.state.email_sender = _FakeEmailSender()
    headers = _csrf_headers(client)
    email = "audit@example.com"
    with caplog.at_level(logging.INFO, logger="documind.security"):
        assert client.post(
            "/auth/login", headers=headers,
            json={"email": email, "password": "WrongPassword999!"},
        ).status_code == 401
        session = _bootstrap(client, email)
    audit_lines = [line for line in caplog.text.splitlines() if "SECURITY_AUDIT" in line]
    assert any("event=login outcome=failure" in line for line in audit_lines)
    assert any(
        "event=login outcome=success" in line and f"actor={session['user']['id']}" in line
        for line in audit_lines
    )
    for line in audit_lines:
        assert email not in line
        assert PASSWORD not in line
        assert "WrongPassword999" not in line


# --------------------------------------------------------------------------- Task 12: backoff
def test_backoff_escalates_and_resets_on_success():
    clock = [1000.0]
    backoff = LoginBackoff(threshold=3, base_seconds=2.0, max_seconds=10.0, now=lambda: clock[0])
    email = "victim@example.com"
    backoff.record_failure(email)
    backoff.record_failure(email)
    backoff.check(email)  # below threshold: no cooldown yet
    backoff.record_failure(email)
    with pytest.raises(AppError) as exc:
        backoff.check(email)
    assert exc.value.status_code == 429 and exc.value.code == "RATE_LIMITED"
    clock[0] += 2.0
    backoff.check(email)  # first cooldown (2s) elapsed
    backoff.record_failure(email)  # 4th failure -> 4s cooldown
    with pytest.raises(AppError):
        backoff.check(email)
    clock[0] += 4.0
    backoff.check(email)
    backoff.record_success(email)
    backoff.check(email)
    backoff.record_failure(email)
    backoff.check(email)  # counter restarted: 1 failure is below threshold again


def test_login_backoff_blocks_correct_password_until_cooldown_elapses(make_api):
    client = make_api(JWT_SECRET=JWT)
    client.app.state.email_sender = _FakeEmailSender()
    email = "backoff-http@example.com"
    _bootstrap(client, email)
    clock = [5000.0]
    client.app.state.login_backoff = LoginBackoff(
        threshold=2, base_seconds=60.0, max_seconds=60.0, now=lambda: clock[0]
    )
    headers = _csrf_headers(client)
    for _ in range(2):
        r = client.post(
            "/auth/login", headers=headers,
            json={"email": email, "password": "WrongPassword999!"},
        )
        assert r.status_code == 401 and r.json()["error"]["code"] == "INVALID_CREDENTIALS"
    blocked = client.post("/auth/login", headers=headers, json={"email": email, "password": PASSWORD})
    assert blocked.status_code == 429 and blocked.json()["error"]["code"] == "RATE_LIMITED"
    clock[0] += 61.0
    allowed = client.post("/auth/login", headers=headers, json={"email": email, "password": PASSWORD})
    assert allowed.status_code == 200, allowed.text


# --------------------------------------------------------------------------- Task 13: breached
def test_breached_range_parsing():
    text = _breached_range("password", count=123)
    assert is_breached_in_range("password", text) is True
    assert is_breached_in_range("password", _breached_range("password", count=0)) is False
    assert is_breached_in_range("some-other-password", text) is False
    assert is_breached_in_range("password", "") is False


def test_signup_rejects_breached_password(make_api, monkeypatch):
    client = make_api(JWT_SECRET=JWT, BREACHED_PASSWORD_CHECK_ENABLED="true")
    client.app.state.email_sender = _FakeEmailSender()

    async def fake_fetch(prefix, timeout):
        assert prefix == hashlib.sha1(PASSWORD.encode()).hexdigest().upper()[:5]
        return _breached_range(PASSWORD)

    monkeypatch.setattr("app.auth.breached._fetch_range", fake_fetch)
    r = client.post(
        "/auth/signup", headers=_csrf_headers(client),
        json={"email": "breached@example.com", "password": PASSWORD},
    )
    assert r.status_code == 400 and r.json()["error"]["code"] == "BREACHED_PASSWORD"


def test_breach_check_unavailable_fails_closed(make_api, monkeypatch):
    client = make_api(JWT_SECRET=JWT, BREACHED_PASSWORD_CHECK_ENABLED="true")

    async def failing_fetch(prefix, timeout):
        raise httpx.ConnectError("no network in tests")

    monkeypatch.setattr("app.auth.breached._fetch_range", failing_fetch)
    r = client.post(
        "/auth/signup", headers=_csrf_headers(client),
        json={"email": "unavailable@example.com", "password": PASSWORD},
    )
    assert r.status_code == 503 and r.json()["error"]["code"] == "PASSWORD_CHECK_UNAVAILABLE"


def test_reset_with_breached_password_does_not_consume_token(make_api, monkeypatch):
    client = make_api(JWT_SECRET=JWT, BREACHED_PASSWORD_CHECK_ENABLED="true")
    client.app.state.email_sender = _FakeEmailSender()

    async def clean_fetch(prefix, timeout):
        return "00000000000000000000000000000000000:1\n"

    # Fake the range fetch BEFORE bootstrap: signup itself breach-checks, and this
    # test must never depend on (or attempt) a real network call to the provider.
    monkeypatch.setattr("app.auth.breached._fetch_range", clean_fetch)
    email = "reset-breached@example.com"
    _bootstrap(client, email)
    headers = _csrf_headers(client)
    assert client.post(
        "/auth/request-password-reset", headers=headers, json={"email": email}
    ).status_code == 200
    token = client.app.state.email_sender.reset_tokens[-1][1]

    async def fake_fetch(prefix, timeout):
        return _breached_range("BreachedButLongEnough42")

    monkeypatch.setattr("app.auth.breached._fetch_range", fake_fetch)
    refused = client.post(
        "/auth/reset-password", headers=headers,
        json={"token": token, "password": "BreachedButLongEnough42"},
    )
    assert refused.status_code == 400
    assert refused.json()["error"]["code"] == "BREACHED_PASSWORD"

    async def clean_fetch(prefix, timeout):
        return "00000000000000000000000000000000000:1\n"

    monkeypatch.setattr("app.auth.breached._fetch_range", clean_fetch)
    accepted = client.post(
        "/auth/reset-password", headers=headers,
        json={"token": token, "password": "BrandNewPassword4242"},
    )
    assert accepted.status_code == 200, accepted.text


# --------------------------------------------------------------------------- Task 14: TOTP/MFA
def test_totp_matches_rfc4226_vectors():
    # ASCII seed from RFC 4226 Appendix D, base32-encoded as an authenticator would hold it.
    import base64

    secret_b32 = base64.b32encode(b"12345678901234567890").decode("ascii").rstrip("=")
    assert totp_module.hotp(b"12345678901234567890", 0) == "755224"
    assert totp_module.hotp(b"12345678901234567890", 1) == "287082"
    assert totp_module.hotp(b"12345678901234567890", 2) == "359152"
    code = totp_module.totp(secret_b32, at=59.0)  # time-step 1
    assert code == "287082"
    assert totp_module.verify_totp(secret_b32, code, at=59.0) == 1
    assert totp_module.verify_totp(secret_b32, "000000", at=59.0) is None
    assert totp_module.verify_totp(secret_b32, "not-a-code", at=59.0) is None


def test_mfa_secret_encryption_roundtrip_and_wrong_key_fails_closed():
    settings = Settings(jwt_secret="x" * 48)
    secret = totp_module.generate_secret()
    encrypted = totp_module.encrypt_secret(secret, settings)
    assert secret not in encrypted
    assert totp_module.decrypt_secret(encrypted, settings) == secret
    with pytest.raises(AppError):
        totp_module.decrypt_secret(encrypted, Settings(jwt_secret="y" * 48))


class _CodeSupply:
    """Hands out TOTP codes for steps that have not been consumed yet."""

    def __init__(self, secret):
        self.secret = secret
        self.used_steps = set()

    def next_code(self):
        offset = 0
        while True:
            at = time.time() + offset * 30
            step = int(at // 30)
            if step not in self.used_steps:
                self.used_steps.add(step)
                return totp_module.totp(self.secret, at=at)
            offset += 1


def test_mfa_enrol_login_challenge_replay_and_disable(make_api, monkeypatch):
    # Freeze the TOTP clock (module-local seam) so each code uses a fresh time-step
    # without waiting for real 30-second boundaries.
    clock = [(int(time.time() // 30) + 10) * 30 + 5.0]
    monkeypatch.setattr(totp_module.time, "time", lambda: clock[0])

    class _SteppingCodes:
        def __init__(self, secret):
            self.secret = secret

        def next_code(self):
            clock[0] = (int(clock[0] // 30) + 1) * 30 + 5.0
            return totp_module.totp(self.secret, at=clock[0])

    client = make_api(JWT_SECRET=JWT)
    client.app.state.email_sender = _FakeEmailSender()
    email = "mfa-http@example.com"
    session = _bootstrap(client, email)
    headers = _auth_headers(client, session)

    status = client.get("/auth/mfa/status", headers=headers)
    assert status.status_code == 200 and status.json() == {
        "enabled": False,
        "recovery_codes_remaining": 0,
    }

    enrolled = client.post("/auth/mfa/enroll", headers=headers)
    assert enrolled.status_code == 200, enrolled.text
    secret = enrolled.json()["secret"]
    assert enrolled.json()["otpauth_uri"].startswith("otpauth://totp/DocuMind%3A")
    codes = _SteppingCodes(secret)

    # Enrolment alone does not enable MFA: login still completes in one step.
    plain = client.post(
        "/auth/login", headers=_csrf_headers(client),
        json={"email": email, "password": PASSWORD},
    )
    assert plain.status_code == 200 and "access_token" in plain.json()

    confirmed = client.post("/auth/mfa/confirm", headers=headers, json={"code": codes.next_code()})
    assert confirmed.status_code == 200, confirmed.text
    again = client.post("/auth/mfa/enroll", headers=headers)
    assert again.status_code == 409 and again.json()["error"]["code"] == "MFA_ALREADY_ENABLED"

    # Correct password now yields only a challenge: no session, no access token.
    challenge = client.post(
        "/auth/login", headers=_csrf_headers(client),
        json={"email": email, "password": PASSWORD},
    )
    assert challenge.status_code == 200, challenge.text
    body = challenge.json()
    assert body["mfa_required"] is True and "access_token" not in body and body.get("mfa_token")
    mfa_token = body["mfa_token"]

    wrong = client.post(
        "/auth/mfa/verify-login", headers=_csrf_headers(client),
        json={"mfa_token": mfa_token, "code": "000000"},
    )
    assert wrong.status_code == 401 and wrong.json()["error"]["code"] == "INVALID_MFA_CODE"

    code = codes.next_code()
    done = client.post(
        "/auth/mfa/verify-login", headers=_csrf_headers(client),
        json={"mfa_token": mfa_token, "code": code},
    )
    assert done.status_code == 200 and "access_token" in done.json(), done.text

    # Replaying the consumed code, even with a fresh challenge, is refused.
    challenge2 = client.post(
        "/auth/login", headers=_csrf_headers(client),
        json={"email": email, "password": PASSWORD},
    )
    replay = client.post(
        "/auth/mfa/verify-login", headers=_csrf_headers(client),
        json={"mfa_token": challenge2.json()["mfa_token"], "code": code},
    )
    assert replay.status_code == 401 and replay.json()["error"]["code"] == "INVALID_MFA_CODE"

    # Disable requires the password plus a fresh code; afterwards login is one-step again.
    session2 = done.json()
    disabled = client.post(
        "/auth/mfa/disable", headers=_auth_headers(client, session2),
        json={"password": PASSWORD, "code": codes.next_code()},
    )
    assert disabled.status_code == 200, disabled.text
    plain2 = client.post(
        "/auth/login", headers=_csrf_headers(client),
        json={"email": email, "password": PASSWORD},
    )
    assert plain2.status_code == 200 and "access_token" in plain2.json()
    assert "mfa_required" not in plain2.json()


def test_mfa_challenge_token_cannot_act_as_access_token(make_api):
    client = make_api(JWT_SECRET=JWT)
    client.app.state.email_sender = _FakeEmailSender()
    email = "mfa-token-type@example.com"
    session = _bootstrap(client, email)
    headers = _auth_headers(client, session)
    enrolled = client.post("/auth/mfa/enroll", headers=headers).json()
    codes = _CodeSupply(enrolled["secret"])
    assert client.post(
        "/auth/mfa/confirm", headers=headers, json={"code": codes.next_code()}
    ).status_code == 200
    challenge = client.post(
        "/auth/login", headers=_csrf_headers(client),
        json={"email": email, "password": PASSWORD},
    ).json()
    r = client.get(
        "/auth/me",
        headers={
            "Authorization": f"Bearer {challenge['mfa_token']}",
            "X-Session-ID": session["session_id"],
        },
    )
    assert r.status_code == 401


# --------------------------------------------------------------------------- Task 7: downloads
class _CountingObjectClient:
    def __init__(self):
        self.objects = {}
        self.gets = []

    def require_configured(self):
        return None

    def get(self, key):
        self.gets.append(key)
        if key not in self.objects:
            from app.storage.r2 import ObjectNotFound

            raise ObjectNotFound()
        return self.objects[key]

    def put(self, key, data):
        self.objects[key] = data

    def delete(self, key):
        self.objects.pop(key, None)


def test_ensure_session_skips_redundant_upload_download(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("INDEX_SIGNING_KEY", "k" * 48)
    get_settings.cache_clear()
    try:
        from app.schemas import DocumentOut, DocumentStatus
        from app.services.documents import _save_registry
        from app.services.paths import chunks_path, upload_path
        from app.storage.artifacts import R2ArtifactStore
        from app.storage.keys import object_key

        user_id = "11111111-1111-4111-8111-111111111111"
        session_id = "22222222-2222-4222-8222-222222222222"
        document_id = "33333333-3333-4333-8333-333333333333"
        payload = b"immutable-upload-bytes"
        doc = DocumentOut(
            document_id=document_id,
            filename="a.pdf",
            file_type="pdf",
            size_bytes=len(payload),
            status=DocumentStatus.READY,
            created_at="2026-12-10T00:00:00+00:00",
            updated_at="2026-12-10T00:00:00+00:00",
        )
        _save_registry(session_id, [doc])
        upload = upload_path(session_id, document_id, "pdf")
        upload.parent.mkdir(parents=True, exist_ok=True)
        upload.write_bytes(payload)

        client = _CountingObjectClient()
        settings = Settings(
            storage_dir=str(tmp_path),
            index_signing_key="k" * 48,
            r2_access_key_id="ak",
            r2_secret_access_key="sk",
            r2_bucket="bucket",
            r2_endpoint="https://s3.example.io",
        )
        store = R2ArtifactStore(settings, client)  # type: ignore[arg-type]
        store.persist_session(session_id, user_id)
        store.persist_document(session_id, user_id, document_id, "pdf")

        # Force the slow hydration path: only one half of the chunks/index pair exists.
        chunks_path(session_id).parent.mkdir(parents=True, exist_ok=True)
        chunks_path(session_id).write_bytes(b"half-a-pair")
        upload_key = object_key(user_id, document_id, "upload.pdf")

        client.gets.clear()
        store.ensure_session(session_id, user_id)
        assert upload_key not in client.gets  # local copy already matches the registry size

        upload.unlink()
        client.gets.clear()
        store.ensure_session(session_id, user_id)
        assert client.gets.count(upload_key) == 1  # missing locally: downloaded exactly once
        assert upload.read_bytes() == payload
    finally:
        get_settings.cache_clear()
