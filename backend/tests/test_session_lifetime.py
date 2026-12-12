"""D7: 90-day absolute session lifetime and 10-second refresh rotation grace.

Memory tests use the real repository. PostgreSQL tests drive the real SQL branch with a
scripted fake pool, because no live database is available in this environment.
"""
import asyncio
from datetime import timedelta

import pytest

import app.auth.repository as auth_repository
from app.auth import service, tokens
from app.auth.repository import (
    MemoryAuthRepository,
    PostgresAuthRepository,
    RefreshRecord,
    SessionRecord,
    UserRecord,
    iso,
    utcnow,
)
from app.config import Settings
from app.errors import AppError


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    settings = Settings(
        _env_file=None,
        session_absolute_ttl_days=90,
        refresh_rotation_grace_seconds=10,
        refresh_token_ttl_days=30,
    )
    monkeypatch.setattr(auth_repository, "get_settings", lambda: settings)
    return settings


def _run(coro):
    return asyncio.run(coro)


def _user() -> UserRecord:
    now = utcnow()
    return UserRecord(
        id=str(tokens.new_uuid()),
        email="session@example.com",
        password_hash="not-used",
        email_verified_at=iso(now),
        created_at=iso(now),
    )


def _session(user_id: str, *, created_days_ago: int = 0, expires_days: int = 30) -> SessionRecord:
    now = utcnow()
    return SessionRecord(
        id=str(tokens.new_uuid()),
        user_id=user_id,
        created_at=iso(now - timedelta(days=created_days_ago)),
        expires_at=iso(now + timedelta(days=expires_days)),
    )


def _refresh(user_id: str, session_id: str, raw: str) -> RefreshRecord:
    now = utcnow()
    return RefreshRecord(
        token_hash=tokens.hash_token(raw),
        user_id=user_id,
        session_id=session_id,
        family_id=str(tokens.new_uuid()),
        expires_at=iso(now + timedelta(days=30)),
        created_at=iso(now),
    )


def _new_record() -> RefreshRecord:
    now = utcnow()
    return RefreshRecord(
        token_hash="successor-" + str(tokens.new_uuid()),
        user_id="",
        session_id="",
        family_id="",
        expires_at=iso(now + timedelta(days=30)),
        created_at=iso(now),
    )


async def _seed(repo, user, sessions, refresh_records):
    await repo.create_user(user)
    for session in sessions:
        await repo.create_session(session)
    for record in refresh_records:
        await repo.create_refresh_token(record)


# --------------------------------------------------------------------------- memory


def test_absolute_lifetime_rejects_old_session():
    repo = MemoryAuthRepository()
    user = _user()
    raw = tokens.new_opaque_token()
    old = _session(user.id, created_days_ago=91, expires_days=1)
    _run(_seed(repo, user, [old], [_refresh(user.id, old.id, raw)]))

    assert _run(repo.get_session(old.id)) is None
    with pytest.raises(AppError) as exc:
        _run(service.refresh(repo, auth_repository.get_settings(), raw))
    assert exc.value.code == "REFRESH_TOKEN_EXPIRED"


def test_active_session_ids_exclude_sessions_past_the_absolute_cap():
    repo = MemoryAuthRepository()
    user = _user()
    recent = _session(user.id)
    old = _session(user.id, created_days_ago=91, expires_days=1)
    _run(_seed(repo, user, [recent, old], []))

    assert _run(repo.list_active_session_ids(user.id)) == [recent.id]


def test_sliding_refresh_cannot_extend_past_the_cap(monkeypatch):
    repo = MemoryAuthRepository()
    user = _user()
    raw = tokens.new_opaque_token()
    session = _session(user.id, created_days_ago=89, expires_days=1)
    _run(_seed(repo, user, [session], [_refresh(user.id, session.id, raw)]))

    assert _run(repo.rotate_refresh_token(tokens.hash_token(raw), _new_record(), iso(utcnow()))).status == "ok"

    later = utcnow() + timedelta(days=2)  # day 91 since creation
    monkeypatch.setattr(auth_repository, "utcnow", lambda: later)
    assert _run(repo.get_session(session.id)) is None


def test_recent_rotation_grace_does_not_revoke_other_sessions():
    repo = MemoryAuthRepository()
    user = _user()
    raw = tokens.new_opaque_token()
    first = _session(user.id)
    second = _session(user.id)
    _run(_seed(repo, user, [first, second], [_refresh(user.id, first.id, raw)]))
    now = iso(utcnow())

    assert _run(repo.rotate_refresh_token(tokens.hash_token(raw), _new_record(), now)).status == "ok"
    grace = _run(repo.rotate_refresh_token(tokens.hash_token(raw), _new_record(), now))

    assert grace.status == "rotated_recently"
    assert _run(repo.get_session(second.id)) is not None, "grace must not revoke other sessions"


def test_reuse_after_grace_revokes_all_sessions(monkeypatch):
    repo = MemoryAuthRepository()
    user = _user()
    raw = tokens.new_opaque_token()
    first = _session(user.id)
    second = _session(user.id)
    _run(_seed(repo, user, [first, second], [_refresh(user.id, first.id, raw)]))
    now = iso(utcnow())
    _run(repo.rotate_refresh_token(tokens.hash_token(raw), _new_record(), now))

    monkeypatch.setattr(auth_repository, "utcnow", lambda: utcnow() + timedelta(seconds=20))
    result = _run(repo.rotate_refresh_token(tokens.hash_token(raw), _new_record(), now))

    assert result.status == "reuse_detected"
    assert _run(repo.get_session(second.id)) is None


def test_logout_revoked_token_never_gets_grace():
    repo = MemoryAuthRepository()
    user = _user()
    raw = tokens.new_opaque_token()
    session = _session(user.id)
    _run(_seed(repo, user, [session], [_refresh(user.id, session.id, raw)]))

    _run(repo.revoke_refresh_token(tokens.hash_token(raw), iso(utcnow())))
    result = _run(repo.rotate_refresh_token(tokens.hash_token(raw), _new_record(), iso(utcnow())))

    assert result.status == "reuse_detected"


def test_logout_revokes_successor_tokens_after_rotation():
    repo = MemoryAuthRepository()
    user = _user()
    raw = tokens.new_opaque_token()
    session = _session(user.id)
    _run(_seed(repo, user, [session], [_refresh(user.id, session.id, raw)]))

    rotated = _run(repo.rotate_refresh_token(tokens.hash_token(raw), _new_record(), iso(utcnow())))
    assert rotated.status == "ok"
    successor = rotated.new_refresh.token_hash

    # Logging out with the OLD token still ends the session and the successor.
    assert _run(repo.revoke_refresh_token(tokens.hash_token(raw), iso(utcnow()))) == session.id
    assert _run(repo.get_session(session.id)) is None
    assert _run(repo.rotate_refresh_token(successor, _new_record(), iso(utcnow()))).status != "ok"


# --------------------------------------------------------------------------- PostgreSQL (fake pool)


class _Transaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _Cursor:
    def __init__(self, row):
        self._row = row

    async def fetchone(self):
        return self._row

    async def fetchall(self):
        return [self._row] if self._row else []


class _Connection:
    def __init__(self, row):
        self.row = row
        self.row_factory = None
        self.statements = []
        self.session_row = (
            {
                "expires_at": row.get("s_expires_at"),
                "revoked_at": row.get("s_revoked_at"),
                "created_at": row.get("s_created_at"),
            }
            if row
            else None
        )

    async def execute(self, sql, params=None):
        self.statements.append(sql)
        stripped = sql.strip()
        if stripped.startswith("SELECT r.token_hash"):
            return _Cursor(self.row)
        if stripped.startswith("SELECT expires_at, revoked_at, created_at"):
            return _Cursor(self.session_row)
        return _Cursor(None)

    def transaction(self):
        return _Transaction()


class _Pool:
    def __init__(self, connection):
        self.connection_obj = connection

    def connection(self, **kwargs):
        connection = self.connection_obj

        class Manager:
            async def __aenter__(self):
                return connection

            async def __aexit__(self, *args):
                return False

        return Manager()


def _pg_repo(monkeypatch, row):
    repo = PostgresAuthRepository(
        "postgresql://user:pass@localhost:5432/documind?sslmode=disable",
        "postgresql://user:pass@localhost:5432/documind?sslmode=disable",
    )
    connection = _Connection(row)

    async def fake_pool():
        return _Pool(connection)

    monkeypatch.setattr(repo, "_get_pool", fake_pool)
    return repo, connection


def _pg_row(*, created_days_ago=0, revoked_at=None, replaced_by_hash=None, session_revoked=None):
    now = utcnow()
    return {
        "token_hash": "hash",
        "user_id": "user",
        "session_id": "session",
        "family_id": "family",
        "expires_at": now + timedelta(days=1),
        "revoked_at": revoked_at,
        "replaced_by_hash": replaced_by_hash,
        "s_expires_at": now + timedelta(days=1),
        "s_revoked_at": session_revoked,
        "s_created_at": now - timedelta(days=created_days_ago),
        "u_id": "user",
        "u_email": "u@example.com",
        "u_password_hash": "x",
        "u_email_verified_at": now,
        "u_created_at": now,
    }


def test_postgres_get_session_rejects_absolute_expiry(monkeypatch):
    row = {"id": "s", "user_id": "u", "created_at": utcnow() - timedelta(days=91), "expires_at": utcnow() + timedelta(days=1)}
    repo, _ = _pg_repo(monkeypatch, row)

    assert _run(repo.get_session("s")) is None


def test_postgres_grace_only_for_rotation_revocation(monkeypatch):
    now = utcnow()
    repo, conn = _pg_repo(
        monkeypatch,
        _pg_row(revoked_at=now, replaced_by_hash="successor"),
    )

    result = _run(repo.rotate_refresh_token("hash", _new_record(), iso(now)))

    assert result.status == "rotated_recently"
    assert not any(statement.strip().startswith("UPDATE") for statement in conn.statements)


def test_postgres_logout_revocation_is_not_grace(monkeypatch):
    now = utcnow()
    repo, conn = _pg_repo(
        monkeypatch,
        _pg_row(revoked_at=now, replaced_by_hash="successor", session_revoked=now),
    )

    result = _run(repo.rotate_refresh_token("hash", _new_record(), iso(now)))

    assert result.status == "reuse_detected"
    assert any(statement.strip().startswith("UPDATE") for statement in conn.statements)


def test_postgres_absolute_expiry_ends_rotation(monkeypatch):
    repo, _ = _pg_repo(monkeypatch, _pg_row(created_days_ago=91))

    result = _run(repo.rotate_refresh_token("hash", _new_record(), iso(utcnow())))

    assert result.status == "expired"


def test_postgres_logout_revokes_session_for_an_already_rotated_token(monkeypatch):
    class LogoutConnection:
        def __init__(self):
            self.row_factory = None
            self.statements = []

        async def execute(self, sql, params=None):
            self.statements.append(sql)
            if sql.strip().startswith("SELECT session_id"):
                return _Cursor({"session_id": "session-1"})
            return _Cursor(None)

        def transaction(self):
            return _Transaction()

    connection = LogoutConnection()
    repo = PostgresAuthRepository(
        "postgresql://user:pass@localhost:5432/documind?sslmode=disable",
        "postgresql://user:pass@localhost:5432/documind?sslmode=disable",
    )

    async def fake_pool():
        return _Pool(connection)

    monkeypatch.setattr(repo, "_get_pool", fake_pool)

    assert _run(repo.revoke_refresh_token("old-hash", iso(utcnow()))) == "session-1"
    assert connection.statements[0].strip().startswith("SELECT session_id")
    updates = [statement for statement in connection.statements if statement.strip().startswith("UPDATE")]
    assert updates[0].strip().startswith("UPDATE refresh_tokens")
    assert updates[1].strip().startswith("UPDATE auth_sessions")
