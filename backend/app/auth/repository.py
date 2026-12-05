"""Persistence for Day 2 auth data.

The production repository is PostgreSQL (Neon or any compatible server) via psycopg 3.
There is deliberately NO SQLite fallback and NO production in-memory database. The small
in-memory implementation exists only so local development and the test suite can exercise
the flows without external credentials; the app refuses to use it when APP_ENV=production.
"""
import asyncio
import logging
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Literal, Protocol

from app.config import Settings, is_placeholder_database_url
from app.errors import AppError
from app.migrations import resolve_migration_dsn, run_migrations, validate_migration_database_url

logger = logging.getLogger("documind")

EMAIL_KINDS = ("verify_email", "password_reset")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: datetime | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def as_datetime(value: str | datetime | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(value)


def is_expired(value: str | None) -> bool:
    parsed = as_datetime(value)
    return parsed is None or parsed <= utcnow()


class DuplicateEmail(Exception):
    """Raised when two signups race for the same normalized email address."""


@dataclass(frozen=True)
class UserRecord:
    id: str
    email: str
    password_hash: str
    email_verified_at: str | None
    created_at: str


@dataclass(frozen=True)
class SessionRecord:
    id: str
    user_id: str
    created_at: str
    expires_at: str


@dataclass(frozen=True)
class RefreshRecord:
    token_hash: str
    user_id: str
    session_id: str
    family_id: str
    expires_at: str
    created_at: str
    revoked_at: str | None = None
    replaced_by_hash: str | None = None


@dataclass(frozen=True)
class EmailTokenRecord:
    token_hash: str
    user_id: str
    kind: Literal["verify_email", "password_reset"]
    expires_at: str
    created_at: str
    consumed_at: str | None = None


@dataclass(frozen=True)
class RotationResult:
    status: Literal["ok", "invalid", "expired", "reuse_detected"]
    user: UserRecord | None = None
    session_id: str | None = None
    user_id: str | None = None
    new_refresh: RefreshRecord | None = None


class AuthRepository(Protocol):
    """Everything the auth service needs from storage. All methods are async."""

    async def create_user(self, user: UserRecord) -> None: ...

    async def get_user_by_email(self, email: str) -> UserRecord | None: ...

    async def get_user_by_id(self, user_id: str) -> UserRecord | None: ...

    async def mark_email_verified(self, user_id: str, at: str) -> None: ...

    async def update_password_hash(self, user_id: str, password_hash: str) -> None: ...

    async def create_session(self, session: SessionRecord) -> None: ...

    async def get_session(self, session_id: str) -> SessionRecord | None: ...

    async def revoke_session(self, session_id: str, at: str) -> None: ...

    async def list_active_session_ids(self, user_id: str) -> list[str]: ...

    async def create_refresh_token(self, record: RefreshRecord) -> None: ...

    async def rotate_refresh_token(
        self, presented_hash: str, new_record: RefreshRecord, at: str
    ) -> RotationResult: ...

    async def revoke_refresh_token(self, presented_hash: str, at: str) -> str | None: ...

    async def revoke_session_family(self, session_id: str, at: str) -> None: ...

    async def revoke_all_sessions(self, user_id: str, at: str) -> None: ...

    async def create_email_token(self, record: EmailTokenRecord) -> None: ...

    async def consume_email_token(self, token_hash: str, kind: str, at: str) -> str | None: ...

    async def delete_email_tokens(self, user_id: str, kind: str) -> None: ...

    async def ping(self) -> None: ...

    async def close(self) -> None: ...


# --------------------------------------------------------------------------- local only
class MemoryAuthRepository:
    """Process-local repository for development/tests. Never selected in production."""

    def __init__(self) -> None:
        self._users: dict[str, UserRecord] = {}
        self._emails: dict[str, str] = {}
        self._sessions: dict[str, SessionRecord] = {}
        self._refresh: dict[str, RefreshRecord] = {}
        self._email_tokens: dict[str, EmailTokenRecord] = {}
        self._lock = asyncio.Lock()

    async def create_user(self, user: UserRecord) -> None:
        async with self._lock:
            if user.email in self._emails:
                raise DuplicateEmail(user.email)
            self._users[user.id] = user
            self._emails[user.email] = user.id

    async def get_user_by_email(self, email: str) -> UserRecord | None:
        async with self._lock:
            user_id = self._emails.get(email)
            return self._users.get(user_id) if user_id else None

    async def get_user_by_id(self, user_id: str) -> UserRecord | None:
        async with self._lock:
            return self._users.get(user_id)

    async def mark_email_verified(self, user_id: str, at: str) -> None:
        async with self._lock:
            user = self._users.get(user_id)
            if user:
                self._users[user_id] = replace(user, email_verified_at=at)

    async def update_password_hash(self, user_id: str, password_hash: str) -> None:
        async with self._lock:
            user = self._users.get(user_id)
            if user:
                self._users[user_id] = replace(user, password_hash=password_hash)

    async def create_session(self, session: SessionRecord) -> None:
        async with self._lock:
            self._sessions[session.id] = session

    async def get_session(self, session_id: str) -> SessionRecord | None:
        async with self._lock:
            session = self._sessions.get(session_id)
            return session if session and not is_expired(session.expires_at) else None

    async def revoke_session(self, session_id: str, at: str) -> None:
        async with self._lock:
            self._sessions.pop(session_id, None)
            for token_hash, record in list(self._refresh.items()):
                if record.session_id == session_id and not record.revoked_at:
                    self._refresh[token_hash] = replace(record, revoked_at=at)

    async def list_active_session_ids(self, user_id: str) -> list[str]:
        async with self._lock:
            return [
                sid
                for sid, session in self._sessions.items()
                if session.user_id == user_id and not is_expired(session.expires_at)
            ]

    async def create_refresh_token(self, record: RefreshRecord) -> None:
        async with self._lock:
            self._refresh[record.token_hash] = record

    def _revoke_all_locked(self, user_id: str, at: str) -> None:
        for sid, session in list(self._sessions.items()):
            if session.user_id == user_id:
                self._sessions.pop(sid, None)
        for token_hash, record in list(self._refresh.items()):
            if record.user_id == user_id and not record.revoked_at:
                self._refresh[token_hash] = replace(record, revoked_at=at)

    async def rotate_refresh_token(
        self, presented_hash: str, new_record: RefreshRecord, at: str
    ) -> RotationResult:
        async with self._lock:
            record = self._refresh.get(presented_hash)
            if record is None:
                return RotationResult(status="invalid")
            user = self._users.get(record.user_id)
            if user is None:
                return RotationResult(status="invalid")
            if record.revoked_at:
                self._revoke_all_locked(user.id, at)
                return RotationResult(status="reuse_detected", user=user, user_id=user.id)
            if is_expired(record.expires_at):
                self._revoke_all_locked(user.id, at)
                return RotationResult(status="expired", user=user, user_id=user.id)
            session = self._sessions.get(record.session_id)
            if session is None or is_expired(session.expires_at):
                return RotationResult(status="invalid", user=user, user_id=user.id)
            # The caller cannot know the owner/family before the lookup, so fill them in here.
            # Without this, the *next* rotation would see a token owned by nobody.
            rotated = replace(
                new_record,
                user_id=record.user_id,
                session_id=record.session_id,
                family_id=record.family_id,
            )
            # A refresh token slides the session forward; otherwise an active user would be
            # logged out at the original absolute deadline even though their token is fresh.
            self._sessions[record.session_id] = replace(session, expires_at=rotated.expires_at)
            self._refresh[presented_hash] = replace(
                record, revoked_at=at, replaced_by_hash=rotated.token_hash
            )
            self._refresh[rotated.token_hash] = rotated
            return RotationResult(
                status="ok", user=user, session_id=session.id, user_id=user.id, new_refresh=rotated
            )

    async def revoke_refresh_token(self, presented_hash: str, at: str) -> str | None:
        async with self._lock:
            record = self._refresh.get(presented_hash)
            if record is None or record.revoked_at:
                return None
            self._refresh[presented_hash] = replace(record, revoked_at=at)
            self._sessions.pop(record.session_id, None)
            return record.session_id

    async def revoke_session_family(self, session_id: str, at: str) -> None:
        async with self._lock:
            for token_hash, record in list(self._refresh.items()):
                if record.session_id == session_id and not record.revoked_at:
                    self._refresh[token_hash] = replace(record, revoked_at=at)
            self._sessions.pop(session_id, None)

    async def revoke_all_sessions(self, user_id: str, at: str) -> None:
        async with self._lock:
            self._revoke_all_locked(user_id, at)

    async def create_email_token(self, record: EmailTokenRecord) -> None:
        async with self._lock:
            self._email_tokens[record.token_hash] = record

    async def consume_email_token(self, token_hash: str, kind: str, at: str) -> str | None:
        async with self._lock:
            record = self._email_tokens.get(token_hash)
            if (
                record is None
                or record.kind != kind
                or record.consumed_at
                or is_expired(record.expires_at)
            ):
                return None
            self._email_tokens[token_hash] = replace(record, consumed_at=at)
            return record.user_id

    async def delete_email_tokens(self, user_id: str, kind: str) -> None:
        async with self._lock:
            for token_hash, record in list(self._email_tokens.items()):
                if record.user_id == user_id and record.kind == kind and not record.consumed_at:
                    self._email_tokens.pop(token_hash, None)

    async def ping(self) -> None:
        return None

    async def close(self) -> None:
        return None


# --------------------------------------------------------------------------- PostgreSQL
class PostgresAuthRepository:
    """Real PostgreSQL repository. Schema is created idempotently on first connection."""

    def __init__(self, dsn: str, migration_dsn: str) -> None:
        self._dsn = dsn
        # Neon pooler URLs are for short app queries; migrations always use the direct
        # endpoint and never fall back to the pooled DSN.
        self._migration_dsn = (migration_dsn or "").strip()
        validate_migration_database_url(self._migration_dsn, allow_local=True)
        self._pool = None
        self._lock = asyncio.Lock()

    async def _get_pool(self):
        if self._pool is None:
            async with self._lock:
                if self._pool is None:
                    import psycopg
                    from psycopg_pool import AsyncConnectionPool

                    pool = AsyncConnectionPool(conninfo=self._dsn, min_size=1, max_size=5, open=False)
                    await pool.open()
                    async with await psycopg.AsyncConnection.connect(self._migration_dsn) as conn:
                        await run_migrations(conn)
                    self._pool = pool
        return self._pool

    @staticmethod
    def _user(row: dict) -> UserRecord:
        return UserRecord(
            id=row["id"],
            email=row["email"],
            password_hash=row["password_hash"],
            email_verified_at=iso(row["email_verified_at"]),
            created_at=iso(row["created_at"]),
        )

    async def create_user(self, user: UserRecord) -> None:
        from psycopg.errors import UniqueViolation

        pool = await self._get_pool()
        try:
            async with pool.connection() as conn:
                await conn.execute(
                    "INSERT INTO users (id, email, password_hash, email_verified_at, created_at) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (
                        user.id,
                        user.email,
                        user.password_hash,
                        as_datetime(user.email_verified_at),
                        as_datetime(user.created_at),
                    ),
                )
        except UniqueViolation:
            raise DuplicateEmail(user.email) from None

    async def _one_user(self, sql: str, params: tuple) -> UserRecord | None:
        pool = await self._get_pool()
        async with pool.connection() as conn:
            conn.row_factory = dict_row()
            cur = await conn.execute(sql, params)
            row = await cur.fetchone()
        return self._user(row) if row else None

    async def get_user_by_email(self, email: str) -> UserRecord | None:
        return await self._one_user("SELECT * FROM users WHERE email = %s", (email,))

    async def get_user_by_id(self, user_id: str) -> UserRecord | None:
        return await self._one_user("SELECT * FROM users WHERE id = %s", (user_id,))

    async def mark_email_verified(self, user_id: str, at: str) -> None:
        pool = await self._get_pool()
        async with pool.connection() as conn:
            await conn.execute(
                "UPDATE users SET email_verified_at = COALESCE(email_verified_at, %s) WHERE id = %s",
                (as_datetime(at), user_id),
            )

    async def update_password_hash(self, user_id: str, password_hash: str) -> None:
        pool = await self._get_pool()
        async with pool.connection() as conn:
            await conn.execute(
                "UPDATE users SET password_hash = %s WHERE id = %s", (password_hash, user_id)
            )

    async def create_session(self, session: SessionRecord) -> None:
        pool = await self._get_pool()
        async with pool.connection() as conn:
            await conn.execute(
                "INSERT INTO auth_sessions (id, user_id, created_at, expires_at) VALUES (%s, %s, %s, %s)",
                (
                    session.id,
                    session.user_id,
                    as_datetime(session.created_at),
                    as_datetime(session.expires_at),
                ),
            )

    async def get_session(self, session_id: str) -> SessionRecord | None:
        pool = await self._get_pool()
        async with pool.connection() as conn:
            conn.row_factory = dict_row()
            cur = await conn.execute(
                "SELECT id, user_id, created_at, expires_at FROM auth_sessions "
                "WHERE id = %s AND revoked_at IS NULL",
                (session_id,),
            )
            row = await cur.fetchone()
        if not row or is_expired(iso(row["expires_at"])):
            return None
        return SessionRecord(
            id=row["id"],
            user_id=row["user_id"],
            created_at=iso(row["created_at"]),
            expires_at=iso(row["expires_at"]),
        )

    async def revoke_session(self, session_id: str, at: str) -> None:
        pool = await self._get_pool()
        async with pool.connection() as conn, conn.transaction():
            await conn.execute(
                "UPDATE auth_sessions SET revoked_at = %s WHERE id = %s AND revoked_at IS NULL",
                (as_datetime(at), session_id),
            )
            await conn.execute(
                "UPDATE refresh_tokens SET revoked_at = %s WHERE session_id = %s AND revoked_at IS NULL",
                (as_datetime(at), session_id),
            )

    async def list_active_session_ids(self, user_id: str) -> list[str]:
        pool = await self._get_pool()
        async with pool.connection() as conn:
            conn.row_factory = dict_row()
            cur = await conn.execute(
                "SELECT id FROM auth_sessions WHERE user_id = %s AND revoked_at IS NULL AND expires_at > now()",
                (user_id,),
            )
            rows = await cur.fetchall()
        return [row["id"] for row in rows]

    async def create_refresh_token(self, record: RefreshRecord) -> None:
        pool = await self._get_pool()
        async with pool.connection() as conn:
            await conn.execute(
                "INSERT INTO refresh_tokens "
                "(token_hash, user_id, session_id, family_id, expires_at, revoked_at, replaced_by_hash, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    record.token_hash,
                    record.user_id,
                    record.session_id,
                    record.family_id,
                    as_datetime(record.expires_at),
                    as_datetime(record.revoked_at),
                    record.replaced_by_hash,
                    as_datetime(record.created_at),
                ),
            )

    async def rotate_refresh_token(
        self, presented_hash: str, new_record: RefreshRecord, at: str
    ) -> RotationResult:
        pool = await self._get_pool()
        async with pool.connection() as conn, conn.transaction():
            conn.row_factory = dict_row()
            cur = await conn.execute(
                "SELECT r.token_hash, r.user_id, r.session_id, r.family_id, r.expires_at, "
                "r.revoked_at, r.replaced_by_hash, s.expires_at AS s_expires_at, s.revoked_at AS s_revoked_at, "
                "u.id AS u_id, u.email AS u_email, u.password_hash AS u_password_hash, "
                "u.email_verified_at AS u_email_verified_at, u.created_at AS u_created_at "
                "FROM refresh_tokens r "
                "JOIN users u ON u.id = r.user_id "
                "JOIN auth_sessions s ON s.id = r.session_id "
                "WHERE r.token_hash = %s FOR UPDATE OF r, s",
                (presented_hash,),
            )
            row = await cur.fetchone()
            if not row:
                return RotationResult(status="invalid")
            user = UserRecord(
                id=row["u_id"],
                email=row["u_email"],
                password_hash=row["u_password_hash"],
                email_verified_at=iso(row["u_email_verified_at"]),
                created_at=iso(row["u_created_at"]),
            )
            if row["revoked_at"] or row["s_revoked_at"]:
                await self._revoke_all_in_conn(conn, user.id, at)
                return RotationResult(status="reuse_detected", user=user, user_id=user.id)
            if is_expired(iso(row["expires_at"])) or is_expired(iso(row["s_expires_at"])):
                await self._revoke_all_in_conn(conn, user.id, at)
                return RotationResult(status="expired", user=user, user_id=user.id)
            await conn.execute(
                "UPDATE refresh_tokens SET revoked_at = %s, replaced_by_hash = %s WHERE token_hash = %s",
                (as_datetime(at), new_record.token_hash, presented_hash),
            )
            await conn.execute(
                "INSERT INTO refresh_tokens "
                "(token_hash, user_id, session_id, family_id, expires_at, revoked_at, replaced_by_hash, created_at) "
                "VALUES (%s, %s, %s, %s, %s, NULL, NULL, %s)",
                (
                    new_record.token_hash,
                    user.id,
                    row["session_id"],
                    row["family_id"],
                    as_datetime(new_record.expires_at),
                    as_datetime(new_record.created_at),
                ),
            )
            # Keep the session alive as long as its refresh token is being renewed.
            await conn.execute(
                "UPDATE auth_sessions SET expires_at = %s WHERE id = %s",
                (as_datetime(new_record.expires_at), row["session_id"]),
            )
            return RotationResult(
                status="ok",
                user=user,
                session_id=row["session_id"],
                user_id=user.id,
                new_refresh=new_record,
            )

    @staticmethod
    async def _revoke_all_in_conn(conn, user_id: str, at: str) -> None:
        stamp = as_datetime(at)
        await conn.execute(
            "UPDATE auth_sessions SET revoked_at = %s WHERE user_id = %s AND revoked_at IS NULL",
            (stamp, user_id),
        )
        await conn.execute(
            "UPDATE refresh_tokens SET revoked_at = %s WHERE user_id = %s AND revoked_at IS NULL",
            (stamp, user_id),
        )

    async def revoke_refresh_token(self, presented_hash: str, at: str) -> str | None:
        pool = await self._get_pool()
        async with pool.connection() as conn, conn.transaction():
            conn.row_factory = dict_row()
            cur = await conn.execute(
                "UPDATE refresh_tokens SET revoked_at = %s "
                "WHERE token_hash = %s AND revoked_at IS NULL RETURNING session_id",
                (as_datetime(at), presented_hash),
            )
            row = await cur.fetchone()
            if row:
                await conn.execute(
                    "UPDATE auth_sessions SET revoked_at = %s WHERE id = %s AND revoked_at IS NULL",
                    (as_datetime(at), row["session_id"]),
                )
            return row["session_id"] if row else None

    async def revoke_session_family(self, session_id: str, at: str) -> None:
        pool = await self._get_pool()
        async with pool.connection() as conn, conn.transaction():
            await conn.execute(
                "UPDATE refresh_tokens SET revoked_at = %s WHERE session_id = %s AND revoked_at IS NULL",
                (as_datetime(at), session_id),
            )
            await conn.execute(
                "UPDATE auth_sessions SET revoked_at = %s WHERE id = %s AND revoked_at IS NULL",
                (as_datetime(at), session_id),
            )

    async def revoke_all_sessions(self, user_id: str, at: str) -> None:
        pool = await self._get_pool()
        async with pool.connection() as conn, conn.transaction():
            await self._revoke_all_in_conn(conn, user_id, at)

    async def create_email_token(self, record: EmailTokenRecord) -> None:
        pool = await self._get_pool()
        async with pool.connection() as conn:
            await conn.execute(
                "INSERT INTO email_tokens (token_hash, user_id, kind, expires_at, consumed_at, created_at) "
                "VALUES (%s, %s, %s, %s, NULL, %s)",
                (
                    record.token_hash,
                    record.user_id,
                    record.kind,
                    as_datetime(record.expires_at),
                    as_datetime(record.created_at),
                ),
            )

    async def consume_email_token(self, token_hash: str, kind: str, at: str) -> str | None:
        pool = await self._get_pool()
        async with pool.connection() as conn, conn.transaction():
            conn.row_factory = dict_row()
            cur = await conn.execute(
                "SELECT user_id, expires_at, consumed_at FROM email_tokens "
                "WHERE token_hash = %s AND kind = %s FOR UPDATE",
                (token_hash, kind),
            )
            row = await cur.fetchone()
            if not row or row["consumed_at"] or is_expired(iso(row["expires_at"])):
                return None
            await conn.execute(
                "UPDATE email_tokens SET consumed_at = %s WHERE token_hash = %s",
                (as_datetime(at), token_hash),
            )
            return row["user_id"]

    async def delete_email_tokens(self, user_id: str, kind: str) -> None:
        pool = await self._get_pool()
        async with pool.connection() as conn:
            await conn.execute(
                "DELETE FROM email_tokens WHERE user_id = %s AND kind = %s AND consumed_at IS NULL",
                (user_id, kind),
            )

    async def ping(self) -> None:
        pool = await self._get_pool()
        async with pool.connection() as conn:
            await conn.execute("SELECT 1")

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None


def dict_row():
    # Imported lazily so the module can be inspected without the database extra installed.
    # psycopg calls a row factory with the cursor, so the factory itself must be returned.
    from psycopg.rows import dict_row as _dict_row

    return _dict_row


def build_repository(settings: Settings) -> AuthRepository:
    """Choose the real database in production; allow a local-only store in development."""
    dsn = settings.database_url.strip()
    if dsn:
        if is_placeholder_database_url(dsn):
            raise AppError(
                503,
                "DATABASE_NOT_CONFIGURED",
                "DATABASE_URL is still a placeholder. The administrator must set a real connection string.",
            )
        return PostgresAuthRepository(dsn, resolve_migration_dsn(settings))
    if settings.is_production:
        raise AppError(
            503,
            "DATABASE_NOT_CONFIGURED",
            "DATABASE_URL is required in production. In-memory storage is never used in production.",
        )
    logger.warning(
        "DATABASE_URL is not set: using a process-local auth store for development. "
        "Accounts and tokens will disappear when the server restarts."
    )
    return MemoryAuthRepository()
