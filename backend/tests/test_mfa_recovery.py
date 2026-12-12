"""Batch 5 Group 3C: MFA recovery-code regression tests.

Everything is offline: the in-memory repository, a fake email sender, a frozen
TOTP clock, and locally computed codes. No codes are ever logged (asserted).
"""
import asyncio
import logging
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jwt
import pytest

from app.auth import passwords, recovery, service, tokens, totp as totp_module
from app.auth.backoff import LoginBackoff
from app.auth.repository import MfaRecord, MemoryAuthRepository, UserRecord, iso, utcnow
from app.config import Settings
from app.errors import AppError
from app.security.rate_limit import RateLimiter
from app.sql_safety import assert_migration_safe

PASSWORD = "CorrectHorseBatteryStaple42"
JWT = "jwt-test-secret-" + "j" * 48
CODE_RE = re.compile(r"^[A-Z2-7]{4}(-[A-Z2-7]{4}){3}$")
WRONG_CODE = "ZZZZ-ZZZZ-ZZZZ-ZZZZ"  # well-formed shape, but never issued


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


def _bootstrap(client, email, password=PASSWORD):
    headers = _csrf(client)
    r = client.post("/auth/signup", headers=headers, json={"email": email, "password": password})
    assert r.status_code == 201, r.text
    token = client.app.state.email_sender.verification_tokens[-1][1]
    assert client.post("/auth/verify-email", headers=headers, json={"token": token}).status_code == 200
    login = client.post("/auth/login", headers=headers, json={"email": email, "password": password})
    assert login.status_code == 200, login.text
    return login.json()


def _auth_headers(client, session):
    return {
        **_csrf(client),
        "Authorization": f"Bearer {session['access_token']}",
        "X-Session-ID": session["session_id"],
    }


class _Stepper:
    """Fresh TOTP code per call, driven by a frozen-stepping clock."""

    def __init__(self, secret, clock):
        self.secret = secret
        self.clock = clock

    def next_code(self):
        self.clock[0] = (int(self.clock[0] // 30) + 1) * 30 + 5.0
        return totp_module.totp(self.secret, at=self.clock[0])


def _setup_mfa(make_api, monkeypatch, email, **env):
    clock = [(int(time.time() // 30) + 10) * 30 + 5.0]
    monkeypatch.setattr(totp_module.time, "time", lambda: clock[0])
    client = make_api(JWT_SECRET=JWT, **env)
    client.app.state.email_sender = _FakeEmailSender()
    session = _bootstrap(client, email)
    headers = _auth_headers(client, session)
    enrolled = client.post("/auth/mfa/enroll", headers=headers)
    assert enrolled.status_code == 200, enrolled.text
    stepper = _Stepper(enrolled.json()["secret"], clock)
    confirmed = client.post(
        "/auth/mfa/confirm", headers=headers, json={"code": stepper.next_code()}
    )
    assert confirmed.status_code == 200, confirmed.text
    return {
        "client": client,
        "session": session,
        "headers": headers,
        "stepper": stepper,
        "codes": confirmed.json()["recovery_codes"],
        "email": email,
    }


def _challenge(client, email):
    r = client.post(
        "/auth/login", headers=_csrf(client), json={"email": email, "password": PASSWORD}
    )
    assert r.status_code == 200 and r.json().get("mfa_required"), r.text
    return r.json()["mfa_token"]


def _recovery_login(client, mfa_token, code):
    return client.post(
        "/auth/mfa/recovery-login",
        headers=_csrf(client),
        json={"mfa_token": mfa_token, "recovery_code": code},
    )


def _status(client, headers):
    r = client.get("/auth/mfa/status", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def _repo(client):
    return client.app.state.auth_repository


def _settings():
    return Settings(_env_file=None, app_env="development", jwt_secret=JWT, email_provider="")


async def _service_user(repo, settings, *, verified=True, email="svc@example.com"):
    user = UserRecord(
        id=str(uuid.uuid4()),
        email=email,
        password_hash=passwords.hash_password(PASSWORD),
        email_verified_at=iso(utcnow()) if verified else None,
        created_at=iso(utcnow()),
    )
    await repo.create_user(user)
    return user


def _expired_challenge(user_id):
    now = datetime.now(timezone.utc)
    return jwt.encode(
        {
            "sub": user_id,
            "typ": "mfa-login",
            "iss": tokens.JWT_ISSUER,
            "aud": tokens.JWT_AUDIENCE,
            "iat": now - timedelta(minutes=10),
            "nbf": now - timedelta(minutes=10),
            "exp": now - timedelta(minutes=5),
            "jti": "expired-test",
        },
        JWT,
        algorithm="HS256",
    )


# --------------------------------------------------------------------- confirm
def test_confirm_returns_ten_codes_once_and_stores_only_hashes(make_api, monkeypatch):
    ctx = _setup_mfa(make_api, monkeypatch, "codes@example.com")
    codes = ctx["codes"]
    assert len(codes) == 10 and len(set(codes)) == 10
    assert all(CODE_RE.fullmatch(c) for c in codes)

    repo = _repo(ctx["client"])
    settings = _settings()
    stored = set(repo._mfa_recovery)
    assert stored == {recovery.hash_recovery_code(recovery.normalize_recovery_code(c), settings) for c in codes}
    assert not (set(codes) & stored)

    status = _status(ctx["client"], ctx["headers"])
    assert status == {"enabled": True, "recovery_codes_remaining": 10}

    # TOTP sign-in still works and does not spend a recovery code.
    token = _challenge(ctx["client"], ctx["email"])
    done = ctx["client"].post(
        "/auth/mfa/verify-login",
        headers=_csrf(ctx["client"]),
        json={"mfa_token": token, "code": ctx["stepper"].next_code()},
    )
    assert done.status_code == 200, done.text
    assert _status(ctx["client"], ctx["headers"])["recovery_codes_remaining"] == 10


def test_failed_confirmation_generates_no_codes(make_api, monkeypatch):
    clock = [(int(time.time() // 30) + 10) * 30 + 5.0]
    monkeypatch.setattr(totp_module.time, "time", lambda: clock[0])
    client = make_api(JWT_SECRET=JWT)
    client.app.state.email_sender = _FakeEmailSender()
    session = _bootstrap(client, "noconfirm@example.com")
    headers = _auth_headers(client, session)
    assert client.post("/auth/mfa/enroll", headers=headers).status_code == 200
    r = client.post("/auth/mfa/confirm", headers=headers, json={"code": "000000"})
    assert r.status_code == 401
    assert _status(client, headers) == {"enabled": False, "recovery_codes_remaining": 0}
    assert _repo(client)._mfa_recovery == {}


# --------------------------------------------------------------------- recovery login
def test_recovery_login_revokes_sessions_disables_mfa_and_spends_code(make_api, monkeypatch, caplog):
    ctx = _setup_mfa(make_api, monkeypatch, "recover@example.com")
    client, codes = ctx["client"], ctx["codes"]
    repo = _repo(client)
    user_id = ctx["session"]["user"]["id"]

    with caplog.at_level(logging.INFO, logger="documind.security"):
        r = _recovery_login(client, _challenge(client, ctx["email"]), codes[0])
    assert r.status_code == 200, r.text
    assert r.json()["mfa_reenrollment_required"] is True
    assert codes[0] not in caplog.text

    # The pre-recovery session is revoked; the recovery session works.
    assert client.get("/auth/sessions", headers=ctx["headers"]).status_code == 401
    new_headers = _auth_headers(client, r.json())
    assert client.get("/auth/sessions", headers=new_headers).status_code == 200

    # MFA and every other code are gone; only the spent code remains, marked used.
    assert user_id not in repo._mfa
    remaining = [rec for rec in repo._mfa_recovery.values() if rec[0] == user_id]
    assert len(remaining) == 1 and remaining[0][2] is not None
    assert _status(client, new_headers) == {"enabled": False, "recovery_codes_remaining": 0}

    # Password-only login works again afterwards (MFA off until re-enrolled).
    plain = client.post(
        "/auth/login", headers=_csrf(client),
        json={"email": ctx["email"], "password": PASSWORD},
    )
    assert plain.status_code == 200 and "access_token" in plain.json()


def test_recovery_replay_and_foreign_codes_fail_with_same_generic_error(make_api, monkeypatch):
    ctx = _setup_mfa(make_api, monkeypatch, "replay@example.com")
    client, codes = ctx["client"], ctx["codes"]
    user_id = ctx["session"]["user"]["id"]
    settings = _settings()

    # Wrong code.
    wrong = _recovery_login(client, _challenge(client, ctx["email"]), WRONG_CODE)
    assert wrong.status_code == 401
    wrong_body = wrong.json()["error"]

    # Foreign user's challenge + this user's code.
    other = _setup_mfa_on(client, monkeypatch, "other@example.com")
    foreign = _recovery_login(client, _challenge(client, "other@example.com"), codes[0])
    assert foreign.status_code == 401
    assert foreign.json()["error"] == wrong_body
    # The foreign attempt did not spend the code.
    assert _status(client, ctx["headers"])["recovery_codes_remaining"] == 10
    assert other["codes"][0] != codes[0]

    # Spend the code properly, then replay it against a fresh crafted challenge.
    ok = _recovery_login(client, _challenge(client, ctx["email"]), codes[0])
    assert ok.status_code == 200, ok.text
    replay_token = tokens.make_mfa_challenge_token(user_id, settings)
    replay = _recovery_login(client, replay_token, codes[0])
    assert replay.status_code == 401
    assert replay.json()["error"] == wrong_body


def _setup_mfa_on(client, monkeypatch, email):
    session = _bootstrap(client, email)
    headers = _auth_headers(client, session)
    enrolled = client.post("/auth/mfa/enroll", headers=headers)
    assert enrolled.status_code == 200, enrolled.text
    secret = enrolled.json()["secret"]
    # The shared frozen clock from _setup_mfa is still installed by monkeypatch.
    code = totp_module.totp(secret)
    confirmed = client.post("/auth/mfa/confirm", headers=headers, json={"code": code})
    assert confirmed.status_code == 200, confirmed.text
    return {"session": session, "headers": headers, "codes": confirmed.json()["recovery_codes"]}


def test_expired_and_garbage_challenges_are_indistinguishable(make_api, monkeypatch):
    ctx = _setup_mfa(make_api, monkeypatch, "expired@example.com")
    client = ctx["client"]
    user_id = ctx["session"]["user"]["id"]
    expired = _recovery_login(client, _expired_challenge(user_id), ctx["codes"][0])
    garbage = _recovery_login(client, "not-a-challenge-token", ctx["codes"][0])
    assert expired.status_code == 401 and garbage.status_code == 401
    assert expired.json()["error"] == garbage.json()["error"]
    assert expired.json()["error"]["code"] == "INVALID_MFA_CHALLENGE"


def test_unverified_account_recovery_login_is_rejected_without_spending(make_api):
    # Service-level: an unverified account never receives a challenge from the
    # login route, but a crafted/legacy challenge must still fail closed.
    repo = MemoryAuthRepository()
    settings = _settings()

    async def scenario():
        user = await _service_user(repo, settings, verified=False)
        secret, _uri = await service.enroll_mfa(repo, settings, user)
        codes = await service.confirm_mfa(repo, settings, user.id, totp_module.totp(secret))
        challenge = tokens.make_mfa_challenge_token(user.id, settings)
        with pytest.raises(AppError) as exc:
            await service.complete_mfa_recovery_login(repo, settings, challenge, codes[0])
        assert exc.value.code == "INVALID_MFA_CODE"
        assert await repo.count_mfa_recovery_codes(user.id) == 10
        assert await repo.get_mfa(user.id) is not None  # MFA untouched

    asyncio.run(scenario())


# --------------------------------------------------------------------- regeneration
def test_regeneration_requires_password_and_totp_and_invalidates_old_codes(make_api, monkeypatch):
    ctx = _setup_mfa(make_api, monkeypatch, "regen@example.com")
    client, headers, stepper, old_codes = (
        ctx["client"], ctx["headers"], ctx["stepper"], ctx["codes"],
    )
    url = "/auth/mfa/recovery-codes/regenerate"

    def regen(password, code):
        return client.post(url, headers=headers, json={"password": password, "code": code})

    assert regen("WrongPassword999!", stepper.next_code()).status_code == 401
    assert regen(PASSWORD, "000000").status_code == 401
    assert _status(client, headers)["recovery_codes_remaining"] == 10

    done = regen(PASSWORD, stepper.next_code())
    assert done.status_code == 200, done.text
    new_codes = done.json()["recovery_codes"]
    assert len(new_codes) == 10 and set(new_codes).isdisjoint(old_codes)
    assert _status(client, headers)["recovery_codes_remaining"] == 10

    old_attempt = _recovery_login(client, _challenge(client, ctx["email"]), old_codes[0])
    assert old_attempt.status_code == 401
    new_attempt = _recovery_login(client, _challenge(client, ctx["email"]), new_codes[0])
    assert new_attempt.status_code == 200, new_attempt.text


def test_regeneration_when_mfa_disabled_is_conflict(make_api, monkeypatch):
    ctx = _setup_mfa(make_api, monkeypatch, "regenoff@example.com")
    client, headers = ctx["client"], ctx["headers"]
    done = client.post(
        "/auth/mfa/disable", headers=headers,
        json={"password": PASSWORD, "code": ctx["stepper"].next_code()},
    )
    assert done.status_code == 200, done.text
    r = client.post(
        "/auth/mfa/recovery-codes/regenerate", headers=headers,
        json={"password": PASSWORD, "code": ctx["stepper"].next_code()},
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "MFA_NOT_ENABLED"


# --------------------------------------------------------------------- cleanup paths
def test_disable_and_account_delete_remove_all_recovery_codes(make_api, monkeypatch):
    ctx = _setup_mfa(make_api, monkeypatch, "cleanup@example.com")
    client, headers, repo = ctx["client"], ctx["headers"], None
    repo = _repo(client)
    user_id = ctx["session"]["user"]["id"]
    assert len([r for r in repo._mfa_recovery.values() if r[0] == user_id]) == 10

    assert client.post(
        "/auth/mfa/disable", headers=headers,
        json={"password": PASSWORD, "code": ctx["stepper"].next_code()},
    ).status_code == 200
    assert not [r for r in repo._mfa_recovery.values() if r[0] == user_id]

    # Re-enrol, then delete the account: codes must not outlive the user.
    ctx2 = _setup_mfa_on(client, monkeypatch, "cleanup2@example.com")
    # (setup on the same client created a second account; delete THAT easily via
    # its own session while also proving account-delete cleanup on account 1)
    headers1 = _auth_headers(client, _bootstrap_login(client, "cleanup@example.com"))
    # Account 1 has MFA off after disable; turn it back on is unnecessary --
    # prove deletion cleanup on account 2 instead:
    r = client.post(
        "/auth/account/delete", headers=ctx2["headers"],
        json={"password": PASSWORD},
    )
    assert r.status_code == 200, r.text
    user2 = ctx2["session"]["user"]["id"]
    assert not [rec for rec in repo._mfa_recovery.values() if rec[0] == user2]
    assert _status(client, headers1)["enabled"] is False  # account 1 unaffected


def _bootstrap_login(client, email):
    r = client.post(
        "/auth/login", headers=_csrf(client), json={"email": email, "password": PASSWORD}
    )
    assert r.status_code == 200, r.text
    return r.json()


# --------------------------------------------------------------------- unit: atomicity, backoff, limiter
def test_memory_consume_reports_already_used_and_foreign():
    repo = MemoryAuthRepository()
    settings = _settings()
    codes = recovery.generate_recovery_codes(2)
    hashes = recovery.hash_recovery_codes(codes, settings)
    now = iso(utcnow())

    async def scenario():
        u1 = await _service_user(repo, settings, email="one@example.com")
        u2 = await _service_user(repo, settings, email="two@example.com")
        for u in (u1, u2):
            await repo.upsert_mfa(MfaRecord(user_id=u.id, secret_encrypted="x", enabled_at=now))
        await repo.replace_mfa_recovery_codes(u1.id, hashes, now)
        # Foreign user presenting user1's code hash.
        assert await repo.consume_mfa_recovery_code(u2.id, hashes[0], now) == "invalid"
        # Mark used directly, then a second spend reports already_used.
        repo._mfa_recovery[hashes[0]] = (u1.id, now, now)
        assert await repo.consume_mfa_recovery_code(u1.id, hashes[0], now) == "already_used"
        # The other code still works and revokes everything.
        assert await repo.consume_mfa_recovery_code(u1.id, hashes[1], now) == "ok"
        assert await repo.get_mfa(u1.id) is None
        assert await repo.count_mfa_recovery_codes(u1.id) == 0

    asyncio.run(scenario())


def test_concurrent_double_use_spends_exactly_one_code():
    repo = MemoryAuthRepository()
    settings = _settings()
    codes = recovery.generate_recovery_codes(3)
    hashes = recovery.hash_recovery_codes(codes, settings)
    now = iso(utcnow())

    async def scenario():
        user = await _service_user(repo, settings)
        await repo.upsert_mfa(MfaRecord(user_id=user.id, secret_encrypted="x", enabled_at=now))
        await repo.replace_mfa_recovery_codes(user.id, hashes, now)
        results = await asyncio.gather(
            repo.consume_mfa_recovery_code(user.id, hashes[0], now),
            repo.consume_mfa_recovery_code(user.id, hashes[0], now),
        )
        assert results.count("ok") == 1
        assert results.count("mfa_not_enabled") == 1

    asyncio.run(scenario())


def test_recovery_failures_feed_backoff_and_then_block():
    repo = MemoryAuthRepository()
    settings = _settings()
    backoff = LoginBackoff(threshold=2, base_seconds=60.0, max_seconds=60.0)

    async def scenario():
        user = await _service_user(repo, settings)
        secret, _uri = await service.enroll_mfa(repo, settings, user)
        codes = await service.confirm_mfa(repo, settings, user.id, totp_module.totp(secret))
        challenge = tokens.make_mfa_challenge_token(user.id, settings)
        for _ in range(2):
            with pytest.raises(AppError) as exc:
                await service.complete_mfa_recovery_login(
                    repo, settings, challenge, WRONG_CODE, backoff=backoff
                )
            assert exc.value.code == "INVALID_MFA_CODE"
        # Third attempt is refused by backoff before the code is even checked,
        # so the genuine code is NOT spent while blocked.
        with pytest.raises(AppError) as exc:
            await service.complete_mfa_recovery_login(
                repo, settings, challenge, codes[0], backoff=backoff
            )
        assert exc.value.code == "RATE_LIMITED"
        assert await repo.count_mfa_recovery_codes(user.id) == 10

    asyncio.run(scenario())


def test_per_user_attempt_limiter_blocks_recovery_guessing(make_api, monkeypatch):
    ctx = _setup_mfa(make_api, monkeypatch, "limited@example.com", MFA_ATTEMPT_LIMIT_PER_MINUTE="2")
    client = ctx["client"]
    token = _challenge(client, ctx["email"])
    for _ in range(2):
        assert _recovery_login(client, token, WRONG_CODE).status_code == 401
    blocked = _recovery_login(client, token, ctx["codes"][0])
    assert blocked.status_code == 429 and blocked.json()["error"]["code"] == "RATE_LIMITED"
    assert _status(client, ctx["headers"])["recovery_codes_remaining"] == 10


def test_migration_004_is_add_only_and_passes_safety_checker():
    sql = Path(__file__).resolve().parents[1] / "migrations" / "004_mfa_recovery_codes.sql"
    statements = assert_migration_safe(sql.read_text(encoding="utf-8"))
    assert all(s.startswith(("CREATE TABLE", "CREATE INDEX")) for s in statements)
    assert "mfa_recovery_codes" in sql.read_text(encoding="utf-8")
