"""Batch 5 Group 3C: structured SECURITY_AUDIT coverage regression tests.

Each new event must be emitted exactly once with stable outcome/reason enums,
and no secret or content sentinel may ever appear in an audit line.
"""
import asyncio
import json
import logging
import uuid
from pathlib import Path

import pytest

from app.auth import passwords, service, tokens, totp as totp_module
from app.auth.repository import MemoryAuthRepository, UserRecord, iso, utcnow
from app.config import Settings
from app.errors import AppError
from app.logging_config import JsonFormatter
from app.services.paths import registry_path
from tests.helpers import PDF_MIME, make_pdf

PASSWORD = "CorrectHorseBatteryStaple42"
JWT = "jwt-test-secret-" + "j" * 48
SENTINELS = [
    PASSWORD,
    "SENTINEL-SECRET-TOKEN",
    "SENTINEL-QUESTION",
    "SENTINEL-ANSWER",
    "SENTINEL-FILENAME.pdf",
    "SENTINEL-DOCUMENT-CONTENT",
]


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


def _csrf(client):
    if not client.cookies.get("documind_csrf"):
        client.get("/auth/csrf")
    return {"X-CSRF-Token": client.cookies.get("documind_csrf")}


def _signup_verify_login(client, email):
    headers = _csrf(client)
    assert client.post(
        "/auth/signup", headers=headers, json={"email": email, "password": PASSWORD}
    ).status_code == 201
    token = client.app.state.email_sender.verification_tokens[-1][1]
    assert client.post(
        "/auth/verify-email", headers=headers, json={"token": token}
    ).status_code == 200
    login = client.post(
        "/auth/login", headers=headers, json={"email": email, "password": PASSWORD}
    )
    assert login.status_code == 200, login.text
    return login.json()


def _audit_lines(caplog):
    return [ln for ln in caplog.text.splitlines() if "SECURITY_AUDIT" in ln]


def _assert_no_sentinels(lines):
    for line in lines:
        for sentinel in SENTINELS:
            assert sentinel not in line, line


@pytest.fixture
def api(make_api):
    client = make_api(JWT_SECRET=JWT)
    client.app.state.email_sender = _FakeEmailSender()
    return client


# --------------------------------------------------------------------- refresh reuse
def test_refresh_reuse_emits_one_structured_event_without_token(make_api, caplog):
    client = make_api(JWT_SECRET=JWT, REFRESH_ROTATION_GRACE_SECONDS="0")
    client.app.state.email_sender = _FakeEmailSender()
    session = _signup_verify_login(client, "reuse-audit@example.com")
    headers = _csrf(client)
    old_refresh = client.cookies.get("documind_refresh")
    assert old_refresh
    rotated = client.post("/auth/refresh", headers=headers)
    assert rotated.status_code == 200, rotated.text

    client.cookies.set("documind_refresh", old_refresh)
    with caplog.at_level(logging.INFO, logger="documind.security"):
        reuse = client.post("/auth/refresh", headers=headers)
    assert reuse.status_code == 401
    assert reuse.json()["error"]["code"] == "SESSION_REUSE_DETECTED"
    lines = [ln for ln in _audit_lines(caplog) if "event=refresh_token_reuse" in ln]
    assert len(lines) == 1
    assert "outcome=detected" in lines[0]
    assert f"actor={session['user']['id']}" in lines[0]
    assert "reason=rotation_reuse" in lines[0]
    assert old_refresh not in lines[0]
    _assert_no_sentinels(lines)


# --------------------------------------------------------------------- reset / verify
def test_password_reset_and_email_verified_emit_actor_events(api, caplog):
    client = api
    headers = _csrf(client)
    email = "reset-audit@example.com"

    with caplog.at_level(logging.INFO, logger="documind.security"):
        assert client.post(
            "/auth/signup", headers=headers, json={"email": email, "password": PASSWORD}
        ).status_code == 201
        caplog.clear()
        verify_token = client.app.state.email_sender.verification_tokens[-1][1]
        assert client.post(
            "/auth/verify-email", headers=headers, json={"token": verify_token}
        ).status_code == 200
        lines = _audit_lines(caplog)
        assert len(lines) == 1
        assert "event=email_verified outcome=success" in lines[0]
        assert verify_token not in lines[0]

        assert client.post(
            "/auth/request-password-reset", headers=headers, json={"email": email}
        ).status_code == 200
        caplog.clear()
        reset_token = client.app.state.email_sender.reset_tokens[-1][1]
        new_password = "NewCorrectHorseBattery99!"
        assert client.post(
            "/auth/reset-password", headers=headers,
            json={"token": reset_token, "password": new_password},
        ).status_code == 200
        lines = _audit_lines(caplog)
        assert len(lines) == 1
        assert "event=password_reset outcome=success" in lines[0]
        assert reset_token not in lines[0]
        assert new_password not in lines[0]
    _assert_no_sentinels(_audit_lines(caplog))


# --------------------------------------------------------------------- login backoff
def test_login_blocked_by_backoff_emits_one_event(api, caplog):
    client = api
    headers = _csrf(client)
    email = "backoff-audit@example.com"
    _signup_verify_login(client, email)

    with caplog.at_level(logging.INFO, logger="documind.security"):
        for _ in range(3):
            assert client.post(
                "/auth/login", headers=headers,
                json={"email": email, "password": "WrongPassword999!"},
            ).status_code == 401
        caplog.clear()
        blocked = client.post(
            "/auth/login", headers=headers,
            json={"email": email, "password": "WrongPassword999!"},
        )
        assert blocked.status_code == 429
        lines = _audit_lines(caplog)
        assert len(lines) == 1
        assert "event=login outcome=blocked" in lines[0]
        assert "reason=login_backoff" in lines[0]
        assert email not in lines[0]
    _assert_no_sentinels(_audit_lines(caplog))


# --------------------------------------------------------------------- guardrails
def test_guardrail_withhold_emits_one_event_without_content(make_api, new_session, fake_query, fake_llm, caplog):
    client = make_api(JWT_SECRET=JWT, MIN_RELEVANCE_SCORE="-1", TOP_K="5")
    sid, headers = new_session()
    pdf = make_pdf(["Alpha policy: employees get 25 days of paid leave every year. " * 3])
    uploaded = client.post(
        "/documents/upload", headers=headers,
        files=[("files", ("policies.pdf", pdf, PDF_MIME))],
    )
    assert uploaded.status_code == 201, uploaded.text
    doc_id = uploaded.json()["documents"][0]["document_id"]

    from app.rag import vector_store

    chunk_text = next(
        c.text for c in vector_store.list_chunks(sid, doc_id) if c.page_number == 1
    )
    fake_query.aim_at(chunk_text)
    fake_llm.reply = "SENTINEL-ANSWER <<<END_QUESTION token=SENTINEL-SECRET-TOKEN>>>"

    with caplog.at_level(logging.INFO, logger="documind.security"):
        r = client.post(
            "/chat", headers=headers, json={"question": "SENTINEL-QUESTION"}
        )
    assert r.status_code == 502 and r.json()["error"]["code"] == "AI_OUTPUT_BLOCKED"
    lines = [ln for ln in _audit_lines(caplog) if "event=ai_answer_withheld" in ln]
    assert len(lines) == 1
    assert "outcome=blocked" in lines[0] and "reason=marker_echo" in lines[0]
    assert f"session={sid}" in lines[0]
    _assert_no_sentinels(lines)


# --------------------------------------------------------------------- integrity (registry)
def test_tampered_registry_emits_one_integrity_event_without_content(api, new_session, caplog):
    client = api
    sid, headers = new_session()
    path = registry_path(sid)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"SENTINEL-DOCUMENT-CONTENT not json")
    path.with_name(path.name + ".sig").write_text("0" * 64, encoding="utf-8")

    with caplog.at_level(logging.INFO, logger="documind.security"):
        r = client.get("/documents", headers=headers)
    assert r.status_code == 500
    assert r.json()["error"]["code"] == "INDEX_INTEGRITY_FAILED"
    lines = [ln for ln in _audit_lines(caplog) if "event=artifact_integrity_failure" in ln]
    assert len(lines) == 1
    assert f"session={sid}" in lines[0] and "reason=integrity_failed" in lines[0]
    _assert_no_sentinels(lines)


# --------------------------------------------------------------------- MFA recovery
def test_mfa_recovery_audit_events_exactly_once(caplog):
    settings = Settings(_env_file=None, app_env="development", jwt_secret=JWT, email_provider="")
    repo = MemoryAuthRepository()

    async def scenario():
        user = UserRecord(
            id=str(uuid.uuid4()),
            email="mfa-audit@example.com",
            password_hash=passwords.hash_password(PASSWORD),
            email_verified_at=iso(utcnow()),
            created_at=iso(utcnow()),
        )
        await repo.create_user(user)
        secret, _uri = await service.enroll_mfa(repo, settings, user)
        with caplog.at_level(logging.INFO, logger="documind.security"):
            codes = await service.confirm_mfa(repo, settings, user.id, totp_module.totp(secret))
            generated = [ln for ln in _audit_lines(caplog) if "event=mfa_recovery_codes_generated" in ln]
            assert len(generated) == 1 and "outcome=success" in generated[0]

            caplog.clear()
            challenge = tokens.make_mfa_challenge_token(user.id, settings)
            with pytest.raises(AppError):
                await service.complete_mfa_recovery_login(
                    repo, settings, challenge, "ZZZZ-ZZZZ-ZZZZ-ZZZZ"
                )
            failures = [ln for ln in _audit_lines(caplog) if "event=mfa_recovery_login" in ln]
            assert len(failures) == 1 and "outcome=failure" in failures[0]
            assert "reason=invalid_code" in failures[0]

            caplog.clear()
            issued = await service.complete_mfa_recovery_login(
                repo, settings, challenge, codes[0]
            )
            successes = [ln for ln in _audit_lines(caplog) if "event=mfa_recovery_login" in ln]
            assert len(successes) == 1 and "outcome=success" in successes[0]
            assert f"session={issued.session_id}" in successes[0]
            for code in codes:
                assert code not in caplog.text
        return codes

    asyncio.run(scenario())


# --------------------------------------------------------------------- JSON formatter
def test_json_formatter_lifts_structured_audit_fields():
    record = logging.LogRecord(
        name="documind.security",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="SECURITY_AUDIT event=login outcome=success actor=u1 session=s1 reason=- document=d1",
        args=(),
        exc_info=None,
    )
    record.security_event = "login"
    record.audit_outcome = "success"
    record.document_id = "d1"
    parsed = json.loads(JsonFormatter().format(record))
    assert parsed["security_event"] == "login"
    assert parsed["audit_outcome"] == "success"
    assert parsed["document_id"] == "d1"


# --------------------------------------------------------------------- Group 3D: orphan cleanup + upload missing
def test_purge_durable_cleanup_failure_emits_one_orphan_event(caplog):
    from types import SimpleNamespace

    from app.services.deletion import purge_owned_document

    session_id, document_id, user_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    record = SimpleNamespace(file_type="pdf")

    class _Repo:
        async def confirm_row(self, *a, **k):
            return record

        async def delete(self, *a, **k):
            return document_id

        async def list_for_user(self, *a, **k):
            return []

    class _Artifacts:
        def delete_document(self, *a, **k):
            raise RuntimeError("SENTINEL-SECRET-TOKEN durable boom")

    async def scenario():
        return await purge_owned_document(session_id, document_id, user_id, _Repo(), _Artifacts())

    with caplog.at_level(logging.INFO, logger="documind.security"):
        result = asyncio.run(scenario())
    assert result == document_id
    lines = [ln for ln in _audit_lines(caplog) if "event=orphan_cleanup_failure" in ln]
    assert len(lines) == 1
    assert "outcome=failure" in lines[0] and "reason=purge_durable_upload" in lines[0]
    assert f"actor={user_id}" in lines[0] and f"document={document_id}" in lines[0]
    _assert_no_sentinels(lines)


def test_purge_session_repair_failure_emits_one_orphan_event(caplog, monkeypatch):
    from types import SimpleNamespace

    from app.services import deletion as deletion_module
    from app.services.deletion import purge_owned_document

    session_id, document_id, user_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    record = SimpleNamespace(file_type="pdf")

    class _Repo:
        async def confirm_row(self, *a, **k):
            return record

        async def delete(self, *a, **k):
            return document_id

        async def list_for_user(self, *a, **k):
            return [SimpleNamespace(session_id=session_id)]

    class _Artifacts:
        def delete_document(self, *a, **k):
            return None

    def _raise(*a, **k):
        raise RuntimeError("SENTINEL-SECRET-TOKEN repair boom")

    monkeypatch.setattr(deletion_module.document_service, "delete_document", _raise)

    async def scenario():
        return await purge_owned_document(session_id, document_id, user_id, _Repo(), _Artifacts())

    with caplog.at_level(logging.INFO, logger="documind.security"):
        assert asyncio.run(scenario()) == document_id
    lines = [ln for ln in _audit_lines(caplog) if "event=orphan_cleanup_failure" in ln]
    assert len(lines) == 1 and "reason=purge_session_repair" in lines[0]
    _assert_no_sentinels(lines)


def test_local_delete_upload_missing_emits_one_event(tmp_path, monkeypatch, caplog):
    from app.services.paths import upload_path
    from app.storage.artifacts import LocalArtifactStore
    from app.storage.keys import object_key
    from tests.test_storage import _local_session, _write_local_doc

    session_id, document_id = _local_session(tmp_path, monkeypatch)
    _registry, upload = _write_local_doc(session_id, document_id)
    upload.unlink(missing_ok=True)
    assert not upload_path(session_id, document_id, "pdf").exists()
    user_id = "11111111-1111-4111-8111-111111111111"

    with caplog.at_level(logging.INFO, logger="documind.security"):
        LocalArtifactStore().validate_deletion_target(
            session_id, user_id, document_id, "pdf",
            object_key(user_id, document_id, "upload.pdf"),
        )
    lines = [ln for ln in _audit_lines(caplog) if "event=document_delete_upload_missing" in ln]
    assert len(lines) == 1
    assert "outcome=skipped" in lines[0] and "reason=upload_missing_repairable" in lines[0]
    assert f"document={document_id}" in lines[0]
    _assert_no_sentinels(lines)


def test_r2_delete_upload_missing_emits_one_event(tmp_path, monkeypatch, caplog):
    from tests.test_storage import DOCUMENT, SESSION, USER_A, _r2_seeded

    store, http, key, _path, _registry, _repo = _r2_seeded(tmp_path, monkeypatch)
    http.objects.pop(key)

    with caplog.at_level(logging.INFO, logger="documind.security"):
        store.validate_deletion_target(SESSION, USER_A, DOCUMENT, "pdf", key)
    lines = [ln for ln in _audit_lines(caplog) if "event=document_delete_upload_missing" in ln]
    assert len(lines) == 1
    assert "outcome=skipped" in lines[0] and "reason=upload_missing_repairable" in lines[0]
    assert f"actor={USER_A}" in lines[0] and f"document={DOCUMENT}" in lines[0]
    assert key not in lines[0]
    _assert_no_sentinels(lines)


def test_empty_challenge_mfa_failures_emit_events(caplog):
    settings = Settings(_env_file=None, app_env="development", jwt_secret=JWT, email_provider="")
    repo = MemoryAuthRepository()

    async def scenario():
        for fn, event in (
            (service.complete_mfa_login, "mfa_login"),
            (service.complete_mfa_recovery_login, "mfa_recovery_login"),
        ):
            with pytest.raises(AppError) as exc:
                await fn(repo, settings, "", "whatever")
            assert exc.value.code == "INVALID_MFA_CHALLENGE"
            lines = [ln for ln in _audit_lines(caplog) if f"event={event}" in ln]
            assert len(lines) == 1 and "reason=invalid_challenge" in lines[0]
            caplog.clear()

    with caplog.at_level(logging.INFO, logger="documind.security"):
        asyncio.run(scenario())


def test_existing_login_audit_line_shape_is_backward_compatible(api, caplog):
    client = api
    session = _signup_verify_login(client, "compat@example.com")
    with caplog.at_level(logging.INFO, logger="documind.security"):
        caplog.clear()
        assert client.post(
            "/auth/login", headers=_csrf(client),
            json={"email": "compat@example.com", "password": PASSWORD},
        ).status_code == 200
    lines = [ln for ln in _audit_lines(caplog) if "event=login outcome=success" in ln]
    assert len(lines) == 1
    assert f"actor={session['user']['id']}" in lines[0]
    assert "session=" in lines[0] and "reason=" in lines[0]
    _assert_no_sentinels(lines)


# --------------------------------------------------------------------- Group 3E: state-conflict + invalid-token failures
def test_mfa_state_conflict_failures_emit_one_event_each(caplog):
    settings = Settings(_env_file=None, app_env="development", jwt_secret=JWT, email_provider="")
    repo = MemoryAuthRepository()

    async def scenario():
        user = UserRecord(
            id=str(uuid.uuid4()),
            email="state-conflict@example.com",
            password_hash=passwords.hash_password(PASSWORD),
            email_verified_at=iso(utcnow()),
            created_at=iso(utcnow()),
        )
        await repo.create_user(user)

        with pytest.raises(AppError) as exc:
            await service.confirm_mfa(repo, settings, user.id, "123456")
        assert exc.value.code == "MFA_NOT_ENROLLING"
        lines = [ln for ln in _audit_lines(caplog) if "event=mfa_confirm" in ln]
        assert len(lines) == 1 and "reason=not_enrolling" in lines[0]
        caplog.clear()

        with pytest.raises(AppError) as exc:
            await service.disable_mfa(repo, settings, user.id, PASSWORD, "123456")
        assert exc.value.code == "MFA_NOT_ENABLED"
        lines = [ln for ln in _audit_lines(caplog) if "event=mfa_disable" in ln]
        assert len(lines) == 1 and "reason=mfa_not_enabled" in lines[0]
        caplog.clear()

        secret, _uri = await service.enroll_mfa(repo, settings, user)
        await service.confirm_mfa(repo, settings, user.id, totp_module.totp(secret))
        caplog.clear()
        with pytest.raises(AppError) as exc:
            await service.enroll_mfa(repo, settings, user)
        assert exc.value.code == "MFA_ALREADY_ENABLED"
        lines = [ln for ln in _audit_lines(caplog) if "event=mfa_enroll" in ln]
        assert len(lines) == 1 and "reason=already_enabled" in lines[0]

    with caplog.at_level(logging.INFO, logger="documind.security"):
        asyncio.run(scenario())


def test_invalid_token_failures_emit_one_event_each(caplog):
    settings = Settings(_env_file=None, app_env="development", jwt_secret=JWT, email_provider="")
    repo = MemoryAuthRepository()

    async def scenario():
        for fn, args, event in (
            (service.verify_email, (repo, "SENTINEL-SECRET-TOKEN"), "email_verified"),
            (service.verify_email, (repo, ""), "email_verified"),
            (
                service.reset_password,
                (repo, settings, "SENTINEL-SECRET-TOKEN", "NewCorrectHorseBattery99!"),
                "password_reset",
            ),
            (
                service.reset_password,
                (repo, settings, "", "NewCorrectHorseBattery99!"),
                "password_reset",
            ),
        ):
            with pytest.raises(AppError):
                await fn(*args)
            lines = [ln for ln in _audit_lines(caplog) if f"event={event}" in ln]
            assert len(lines) == 1, (event, lines)
            assert "outcome=failure" in lines[0] and "reason=invalid_token" in lines[0]
            assert "SENTINEL-SECRET-TOKEN" not in lines[0]
            caplog.clear()

    with caplog.at_level(logging.INFO, logger="documind.security"):
        asyncio.run(scenario())
