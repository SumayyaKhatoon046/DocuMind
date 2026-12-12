"""Persistence for Day 2 auth data.

The production repository is PostgreSQL (Neon or any compatible server) via psycopg 3.
There is deliberately NO SQLite fallback and NO production in-memory database. The small
in-memory implementation exists only so local development and the test suite can exercise
the flows without external credentials; the app refuses to use it when APP_ENV=production.
"""
import asyncio
import logging
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Literal, Protocol

from app.config import Settings, get_settings, is_placeholder_database_url
from app.db_resilience import db_connection, open_pool_with_retries
from app.errors import AppError
from app.migrations import (
    MigrationError,
    database_tls_kwargs,
    resolve_migration_dsn,
    validate_migration_database_url,
    validate_runtime_database_url,
)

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


def absolute_session_expired(created_at: str | None) -> bool:
    """True when a session is older than the hard cap, measured from creation."""
    created = as_datetime(created_at)
    if created is None:
        return True
    return utcnow() - created > timedelta(days=get_settings().session_absolute_ttl_days)


def within_rotation_grace(revoked_at: str | None) -> bool:
    """True when a rotation revocation happened inside the approved grace window."""
    revoked = as_datetime(revoked_at)
    if revoked is None:
        return False
    return (utcnow() - revoked).total_seconds() <= get_settings().refresh_rotation_grace_seconds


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
class MfaRecord:
    """One user's TOTP enrolment. ``enabled_at`` is None until enrolment is confirmed;
    ``last_used_step`` is the highest TOTP time-step already consumed (single-use codes)."""

    user_id: str
    secret_encrypted: str
    enabled_at: str | None = None
    last_used_step: int | None = None
    created_at: str | None = None
    updated_at: str | None = None


@dataclass(frozen=True)
class RotationResult:
    status: Literal[
        "ok", "invalid", "expired", "reuse_detected", "unverified", "rotated_recently"
    ]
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

    async def change_password_and_revoke_others(
        self, user_id: str, password_hash: str, keep_session_id: str, at: str
    ) -> None: ...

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

    async def list_sessions(self, user_id: str) -> list[SessionRecord]: ...

    async def revoke_other_sessions(
        self, user_id: str, keep_session_id: str, at: str
    ) -> int: ...

    async def delete_user(self, user_id: str) -> None: ...

    async def delete_user_if_no_documents(
        self, user_id: str, count_documents=None
    ) -> int:
        """Delete the user when it owns no documents; return the remaining count.

        The PostgreSQL implementation locks the user row and counts in one transaction.
        ``count_documents`` is used only by the in-memory implementation, which cannot
        query the documents table itself.
        """
        ...

    async def create_email_token(self, record: EmailTokenRecord) -> None: ...

    async def consume_email_token(self, token_hash: str, kind: str, at: str) -> str | None: ...

    async def reset_password_with_token(
        self, token_hash: str, password_hash: str, at: str
    ) -> str | None:
        """Consume a reset token, change the password and revoke every session atomically.

        Returns the owning user_id on success, None when the token is unknown,
        already consumed or expired. Every write (token consumption, password
        hash, refresh-token and session revocation) commits together, or
        nothing does.
        """
        ...

    async def verify_email_with_token(self, token_hash: str, at: str) -> str | None:
        """Consume a verification token and mark the owner verified atomically."""
        ...

    async def delete_email_tokens(self, user_id: str, kind: str) -> None: ...

    # --- TOTP MFA (Batch 1 Task 14) ---
    async def get_mfa(self, user_id: str) -> MfaRecord | None: ...

    async def upsert_mfa(self, record: MfaRecord) -> None:
        """Store a fresh pending enrolment, replacing any unconfirmed one."""
        ...

    async def enable_mfa(self, user_id: str, at: str, step: int) -> bool:
        """Mark enrolment confirmed and consume `step`. False if missing/already enabled."""
        ...

    async def consume_mfa_step(self, user_id: str, step: int) -> bool:
        """Atomically consume a TOTP step. False on replay (step <= last used) or if disabled."""
        ...

    async def delete_mfa(self, user_id: str) -> None: ...

    async def replace_mfa_recovery_codes(
        self, user_id: str, code_hashes: list[str], at: str
    ) -> None:
        """Atomically replace every recovery code for a user with a fresh set."""
        ...

    async def count_mfa_recovery_codes(self, user_id: str) -> int:
        """Number of unused recovery codes for a user."""
        ...

    async def consume_mfa_recovery_code(self, user_id: str, code_hash: str, at: str) -> str:
        """Spend one recovery code in a single transaction.

        On "ok" the code is marked used, MFA and all remaining codes are
        deleted, and every existing session is revoked -- all atomically.
        Returns "ok" | "invalid" | "already_used" | "mfa_not_enabled".
        """
        ...

    async def ping(self) -> None: ...

    async def check_schema(self) -> bool:
        """Read-only readiness check: the required tables exist. Never creates them."""
        ...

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
        self._mfa: dict[str, MfaRecord] = {}
        # code_hash -> (user_id, created_at, used_at)
        self._mfa_recovery: dict[str, tuple[str, str, str | None]] = {}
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
            self._mark_verified_locked(user_id, at)

    def _mark_verified_locked(self, user_id: str, at: str) -> None:
        user = self._users.get(user_id)
        if user:
            self._users[user_id] = replace(
                user, email_verified_at=user.email_verified_at or at
            )

    async def update_password_hash(self, user_id: str, password_hash: str) -> None:
        async with self._lock:
            self._set_password_locked(user_id, password_hash)

    def _set_password_locked(self, user_id: str, password_hash: str) -> None:
        user = self._users.get(user_id)
        if user:
            self._users[user_id] = replace(user, password_hash=password_hash)

    async def change_password_and_revoke_others(
        self, user_id: str, password_hash: str, keep_session_id: str, at: str
    ) -> None:
        async with self._lock:
            user = self._users.get(user_id)
            if user:
                self._users[user_id] = replace(user, password_hash=password_hash)
            for sid, session in list(self._sessions.items()):
                if session.user_id == user_id and sid != keep_session_id:
                    self._sessions.pop(sid, None)
            for token_hash, record in list(self._refresh.items()):
                if (
                    record.user_id == user_id
                    and record.session_id != keep_session_id
                    and not record.revoked_at
                ):
                    self._refresh[token_hash] = replace(record, revoked_at=at)

    async def create_session(self, session: SessionRecord) -> None:
        async with self._lock:
            self._sessions[session.id] = session

    async def get_session(self, session_id: str) -> SessionRecord | None:
        async with self._lock:
            session = self._sessions.get(session_id)
            if (
                session
                and not is_expired(session.expires_at)
                and not absolute_session_expired(session.created_at)
            ):
                return session
            return None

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
                if session.user_id == user_id
                and not is_expired(session.expires_at)
                and not absolute_session_expired(session.created_at)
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
            session = self._sessions.get(record.session_id)
            session_usable = (
                session is not None
                and not is_expired(session.expires_at)
                and not absolute_session_expired(session.created_at)
            )
            if record.revoked_at:
                # Grace applies ONLY to a rotation revocation on a still-usable session.
                # Logout/family revocation removes or revokes the session, so it never does.
                if (
                    record.replaced_by_hash
                    and session_usable
                    and within_rotation_grace(record.revoked_at)
                ):
                    return RotationResult(
                        status="rotated_recently", user=user, user_id=user.id
                    )
                self._revoke_all_locked(user.id, at)
                return RotationResult(status="reuse_detected", user=user, user_id=user.id)
            if is_expired(record.expires_at):
                self._revoke_all_locked(user.id, at)
                return RotationResult(status="expired", user=user, user_id=user.id)
            if session is None or is_expired(session.expires_at):
                return RotationResult(status="invalid", user=user, user_id=user.id)
            if absolute_session_expired(session.created_at):
                self._revoke_all_locked(user.id, at)
                return RotationResult(status="expired", user=user, user_id=user.id)
            if not user.email_verified_at:
                # No rotation and no revocation: the same token stays valid until the
                # user verifies. Rotating here would strand the client on a revoked token
                # and the next attempt would look like reuse.
                return RotationResult(
                    status="unverified", user=user, session_id=session.id, user_id=user.id
                )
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
            if record is None:
                return None
            # Even an already-rotated token identifies its session: logout must revoke the
            # successor tokens too, not silently leave the session alive.
            session_id = record.session_id
            for token_hash, token in list(self._refresh.items()):
                if token.session_id == session_id and not token.revoked_at:
                    self._refresh[token_hash] = replace(token, revoked_at=at)
            self._sessions.pop(session_id, None)
            return session_id

    async def revoke_session_family(self, session_id: str, at: str) -> None:
        async with self._lock:
            for token_hash, record in list(self._refresh.items()):
                if record.session_id == session_id and not record.revoked_at:
                    self._refresh[token_hash] = replace(record, revoked_at=at)
            self._sessions.pop(session_id, None)

    async def revoke_all_sessions(self, user_id: str, at: str) -> None:
        async with self._lock:
            self._revoke_all_locked(user_id, at)

    async def list_sessions(self, user_id: str) -> list[SessionRecord]:
        async with self._lock:
            sessions = [
                session
                for session in self._sessions.values()
                if session.user_id == user_id
                and not is_expired(session.expires_at)
                and not absolute_session_expired(session.created_at)
            ]
        return sorted(sessions, key=lambda session: session.created_at)

    async def revoke_other_sessions(
        self, user_id: str, keep_session_id: str, at: str
    ) -> int:
        async with self._lock:
            doomed = [
                sid
                for sid, session in self._sessions.items()
                if session.user_id == user_id and sid != keep_session_id
            ]
            for sid in doomed:
                self._sessions.pop(sid, None)
            for token_hash, record in list(self._refresh.items()):
                if record.session_id in doomed and not record.revoked_at:
                    self._refresh[token_hash] = replace(record, revoked_at=at)
        return len(doomed)

    async def delete_user(self, user_id: str) -> None:
        async with self._lock:
            self._delete_user_locked(user_id)

    def _delete_user_locked(self, user_id: str) -> None:
        self._users.pop(user_id, None)
        for sid, session in list(self._sessions.items()):
            if session.user_id == user_id:
                self._sessions.pop(sid, None)
        for token_hash, record in list(self._refresh.items()):
            if record.user_id == user_id:
                self._refresh.pop(token_hash, None)
        for token_hash, record in list(self._email_tokens.items()):
            if record.user_id == user_id:
                self._email_tokens.pop(token_hash, None)
        self._mfa.pop(user_id, None)
        for code_hash, record in list(self._mfa_recovery.items()):
            if record[0] == user_id:
                self._mfa_recovery.pop(code_hash, None)

    async def delete_user_if_no_documents(
        self, user_id: str, count_documents=None
    ) -> int:
        async with self._lock:
            remaining = await count_documents(user_id) if count_documents else 0
            if remaining == 0:
                self._delete_user_locked(user_id)
            return remaining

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

    async def reset_password_with_token(
        self, token_hash: str, password_hash: str, at: str
    ) -> str | None:
        async with self._lock:
            record = self._email_tokens.get(token_hash)
            if (
                record is None
                or record.kind != "password_reset"
                or record.consumed_at
                or is_expired(record.expires_at)
                or record.user_id not in self._users
            ):
                return None
            # Snapshot the mutable state so a failure in any later write behaves like a
            # rolled-back SQL transaction: the token is not consumed and nothing changes.
            users = dict(self._users)
            sessions = dict(self._sessions)
            refresh = dict(self._refresh)
            try:
                self._email_tokens[token_hash] = replace(record, consumed_at=at)
                self._set_password_locked(record.user_id, password_hash)
                self._revoke_all_locked(record.user_id, at)
            except BaseException:
                self._users = users
                self._sessions = sessions
                self._refresh = refresh
                self._email_tokens[token_hash] = record
                raise
            return record.user_id

    async def verify_email_with_token(self, token_hash: str, at: str) -> str | None:
        async with self._lock:
            record = self._email_tokens.get(token_hash)
            if (
                record is None
                or record.kind != "verify_email"
                or record.consumed_at
                or is_expired(record.expires_at)
                or record.user_id not in self._users
            ):
                return None
            users = dict(self._users)
            try:
                self._email_tokens[token_hash] = replace(record, consumed_at=at)
                self._mark_verified_locked(record.user_id, at)
            except BaseException:
                self._users = users
                self._email_tokens[token_hash] = record
                raise
            return record.user_id

    async def delete_email_tokens(self, user_id: str, kind: str) -> None:
        async with self._lock:
            for token_hash, record in list(self._email_tokens.items()):
                if record.user_id == user_id and record.kind == kind and not record.consumed_at:
                    self._email_tokens.pop(token_hash, None)

    async def get_mfa(self, user_id: str) -> MfaRecord | None:
        async with self._lock:
            return self._mfa.get(user_id)

    async def upsert_mfa(self, record: MfaRecord) -> None:
        async with self._lock:
            self._mfa[record.user_id] = record

    async def enable_mfa(self, user_id: str, at: str, step: int) -> bool:
        async with self._lock:
            record = self._mfa.get(user_id)
            if record is None or record.enabled_at is not None:
                return False
            self._mfa[user_id] = replace(record, enabled_at=at, last_used_step=step, updated_at=at)
            return True

    async def consume_mfa_step(self, user_id: str, step: int) -> bool:
        async with self._lock:
            record = self._mfa.get(user_id)
            if record is None or record.enabled_at is None:
                return False
            if record.last_used_step is not None and step <= record.last_used_step:
                return False
            self._mfa[user_id] = replace(record, last_used_step=step)
            return True

    async def delete_mfa(self, user_id: str) -> None:
        async with self._lock:
            self._mfa.pop(user_id, None)
            for code_hash, record in list(self._mfa_recovery.items()):
                if record[0] == user_id:
                    self._mfa_recovery.pop(code_hash, None)

    async def replace_mfa_recovery_codes(
        self, user_id: str, code_hashes: list[str], at: str
    ) -> None:
        async with self._lock:
            for code_hash, record in list(self._mfa_recovery.items()):
                if record[0] == user_id:
                    self._mfa_recovery.pop(code_hash, None)
            for code_hash in code_hashes:
                self._mfa_recovery[code_hash] = (user_id, at, None)

    async def count_mfa_recovery_codes(self, user_id: str) -> int:
        async with self._lock:
            return sum(
                1
                for record in self._mfa_recovery.values()
                if record[0] == user_id and record[2] is None
            )

    async def consume_mfa_recovery_code(self, user_id: str, code_hash: str, at: str) -> str:
        async with self._lock:
            mfa = self._mfa.get(user_id)
            if mfa is None or mfa.enabled_at is None:
                return "mfa_not_enabled"
            record = self._mfa_recovery.get(code_hash)
            if record is None or record[0] != user_id:
                return "invalid"
            if record[2] is not None:
                return "already_used"
            self._mfa_recovery[code_hash] = (user_id, record[1], at)
            self._mfa.pop(user_id, None)
            for other_hash, other in list(self._mfa_recovery.items()):
                if other[0] == user_id and other_hash != code_hash:
                    self._mfa_recovery.pop(other_hash, None)
            self._revoke_all_locked(user_id, at)
            return "ok"

    async def ping(self) -> None:
        return None

    async def check_schema(self) -> bool:
        # In-memory records imply their own structure; there is no SQL schema.
        return True

    async def close(self) -> None:
        return None


# --------------------------------------------------------------------------- PostgreSQL
class PostgresAuthRepository:
    """Real PostgreSQL repository backed by the explicit auth migrations."""

    _REQUIRED_COLUMNS = frozenset(
        {
            ("users", "id"),
            ("users", "email"),
            ("users", "password_hash"),
            ("users", "email_verified_at"),
            ("users", "created_at"),
            ("auth_sessions", "id"),
            ("auth_sessions", "user_id"),
            ("auth_sessions", "created_at"),
            ("auth_sessions", "expires_at"),
            ("auth_sessions", "revoked_at"),
            ("refresh_tokens", "token_hash"),
            ("refresh_tokens", "user_id"),
            ("refresh_tokens", "session_id"),
            ("refresh_tokens", "family_id"),
            ("refresh_tokens", "expires_at"),
            ("refresh_tokens", "revoked_at"),
            ("refresh_tokens", "replaced_by_hash"),
            ("refresh_tokens", "created_at"),
            ("email_tokens", "token_hash"),
            ("email_tokens", "user_id"),
            ("email_tokens", "kind"),
            ("email_tokens", "expires_at"),
            ("email_tokens", "consumed_at"),
            ("email_tokens", "created_at"),
            ("user_mfa", "user_id"),
            ("user_mfa", "secret_encrypted"),
            ("user_mfa", "enabled_at"),
            ("user_mfa", "last_used_step"),
            ("user_mfa", "created_at"),
            ("user_mfa", "updated_at"),
            ("mfa_recovery_codes", "code_hash"),
            ("mfa_recovery_codes", "user_id"),
            ("mfa_recovery_codes", "created_at"),
            ("mfa_recovery_codes", "used_at"),
        }
    )
    _REQUIRED_INDEXES = frozenset(
        {
            "auth_sessions_user_idx",
            "refresh_tokens_user_idx",
            "refresh_tokens_session_idx",
            "refresh_tokens_family_idx",
            "email_tokens_user_kind_idx",
            "mfa_recovery_codes_user_idx",
        }
    )
    _REQUIRED_CONSTRAINTS = frozenset(
        {
            ("users", "id", "PRIMARY KEY", None, None),
            ("users", "email", "UNIQUE", None, None),
            ("auth_sessions", "id", "PRIMARY KEY", None, None),
            ("auth_sessions", "user_id", "FOREIGN KEY", "users", "id"),
            ("refresh_tokens", "token_hash", "PRIMARY KEY", None, None),
            ("refresh_tokens", "user_id", "FOREIGN KEY", "users", "id"),
            (
                "refresh_tokens",
                "session_id",
                "FOREIGN KEY",
                "auth_sessions",
                "id",
            ),
            ("email_tokens", "token_hash", "PRIMARY KEY", None, None),
            ("email_tokens", "user_id", "FOREIGN KEY", "users", "id"),
            ("user_mfa", "user_id", "PRIMARY KEY", None, None),
            ("user_mfa", "user_id", "FOREIGN KEY", "users", "id"),
            ("mfa_recovery_codes", "code_hash", "PRIMARY KEY", None, None),
            ("mfa_recovery_codes", "user_id", "FOREIGN KEY", "users", "id"),
        }
    )

    def __init__(
        self, dsn: str, migration_dsn: str, *, is_production: bool | None = None
    ) -> None:
        if is_production is None:
            is_production = get_settings().is_production
        self._is_production = is_production
        self._dsn = (dsn or "").strip()
        validate_runtime_database_url(self._dsn, is_production=is_production)
        # Neon pooler URLs are for short app queries; migrations always use the direct
        # endpoint and never fall back to the pooled DSN.
        self._migration_dsn = (migration_dsn or "").strip()
        validate_migration_database_url(
            self._migration_dsn, allow_local=not is_production
        )
        self._pool = None
        self._lock = asyncio.Lock()

    async def _get_pool(self):
        if self._pool is None:
            async with self._lock:
                if self._pool is None:
                    settings = get_settings()

                    async def _initialize():
                        # Only this idempotent initialisation is retried. A failed pool is
                        # always closed before another attempt. Migrations are NEVER run
                        # here: they are an explicit operator step (scripts/migrate.py).
                        from psycopg_pool import AsyncConnectionPool

                        pool = AsyncConnectionPool(
                            conninfo=self._dsn,
                            min_size=settings.database_pool_min_size,
                            max_size=settings.database_pool_max_size,
                            open=False,
                            timeout=settings.database_pool_timeout_seconds,
                            # libpq connection deadline for every new connection.
                            # Keyword parameters override the DSN's sslmode, so a legacy
                            # sslmode=require URL is still verified as verify-full.
                            kwargs={
                                "connect_timeout": settings.database_connect_timeout_seconds,
                                **database_tls_kwargs(
                                    self._dsn, is_production=self._is_production
                                ),
                            },
                        )
                        try:
                            await pool.open()
                        except BaseException:
                            await pool.close()
                            raise
                        return pool

                    self._pool = await open_pool_with_retries(
                        _initialize, attempts=settings.database_connect_max_attempts
                    )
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
            async with db_connection(pool) as conn:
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
        async with db_connection(pool) as conn:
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
        async with db_connection(pool) as conn:
            await conn.execute(
                "UPDATE users SET email_verified_at = COALESCE(email_verified_at, %s) WHERE id = %s",
                (as_datetime(at), user_id),
            )

    async def update_password_hash(self, user_id: str, password_hash: str) -> None:
        pool = await self._get_pool()
        async with db_connection(pool) as conn:
            await conn.execute(
                "UPDATE users SET password_hash = %s WHERE id = %s", (password_hash, user_id)
            )

    async def change_password_and_revoke_others(
        self, user_id: str, password_hash: str, keep_session_id: str, at: str
    ) -> None:
        pool = await self._get_pool()
        async with db_connection(pool) as conn, conn.transaction():
            # One transaction: a failure in either revocation rolls the hash update back.
            await conn.execute(
                "UPDATE users SET password_hash = %s WHERE id = %s",
                (password_hash, user_id),
            )
            await conn.execute(
                "UPDATE refresh_tokens SET revoked_at = %s "
                "WHERE user_id = %s AND session_id <> %s AND revoked_at IS NULL",
                (as_datetime(at), user_id, keep_session_id),
            )
            await conn.execute(
                "UPDATE auth_sessions SET revoked_at = %s "
                "WHERE user_id = %s AND id <> %s AND revoked_at IS NULL",
                (as_datetime(at), user_id, keep_session_id),
            )

    async def create_session(self, session: SessionRecord) -> None:
        pool = await self._get_pool()
        async with db_connection(pool) as conn:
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
        async with db_connection(pool) as conn:
            conn.row_factory = dict_row()
            cur = await conn.execute(
                "SELECT id, user_id, created_at, expires_at FROM auth_sessions "
                "WHERE id = %s AND revoked_at IS NULL",
                (session_id,),
            )
            row = await cur.fetchone()
        if (
            not row
            or is_expired(iso(row["expires_at"]))
            or absolute_session_expired(iso(row["created_at"]))
        ):
            return None
        return SessionRecord(
            id=row["id"],
            user_id=row["user_id"],
            created_at=iso(row["created_at"]),
            expires_at=iso(row["expires_at"]),
        )

    async def revoke_session(self, session_id: str, at: str) -> None:
        pool = await self._get_pool()
        async with db_connection(pool) as conn, conn.transaction():
            # Same lock order everywhere: refresh_tokens (r) before auth_sessions (s).
            await conn.execute(
                "UPDATE refresh_tokens SET revoked_at = %s WHERE session_id = %s AND revoked_at IS NULL",
                (as_datetime(at), session_id),
            )
            await conn.execute(
                "UPDATE auth_sessions SET revoked_at = %s WHERE id = %s AND revoked_at IS NULL",
                (as_datetime(at), session_id),
            )

    async def list_active_session_ids(self, user_id: str) -> list[str]:
        pool = await self._get_pool()
        async with db_connection(pool) as conn:
            conn.row_factory = dict_row()
            cur = await conn.execute(
                "SELECT id, created_at FROM auth_sessions "
                "WHERE user_id = %s AND revoked_at IS NULL AND expires_at > now()",
                (user_id,),
            )
            rows = await cur.fetchall()
        return [
            row["id"]
            for row in rows
            if not absolute_session_expired(iso(row["created_at"]))
        ]

    async def create_refresh_token(self, record: RefreshRecord) -> None:
        pool = await self._get_pool()
        async with db_connection(pool) as conn:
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
        async with db_connection(pool) as conn, conn.transaction():
            conn.row_factory = dict_row()
            cur = await conn.execute(
                "SELECT r.token_hash, r.user_id, r.session_id, r.family_id, r.expires_at, "
                "r.revoked_at, r.replaced_by_hash, "
                "u.id AS u_id, u.email AS u_email, u.password_hash AS u_password_hash, "
                "u.email_verified_at AS u_email_verified_at, u.created_at AS u_created_at "
                "FROM refresh_tokens r "
                "JOIN users u ON u.id = r.user_id "
                "WHERE r.token_hash = %s FOR UPDATE OF r",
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
            # Lock the session SECOND (r -> s everywhere) and read it fresh: the first
            # SELECT's snapshot may predate a concurrent revocation.
            session_cur = await conn.execute(
                "SELECT expires_at, revoked_at, created_at FROM auth_sessions "
                "WHERE id = %s FOR UPDATE",
                (row["session_id"],),
            )
            session_row = await session_cur.fetchone()
            if not session_row:
                return RotationResult(status="invalid", user=user, user_id=user.id)
            session_expires = iso(session_row["expires_at"])
            session_revoked = session_row["revoked_at"]
            session_created = iso(session_row["created_at"])
            session_usable = (
                session_revoked is None
                and not is_expired(session_expires)
                and not absolute_session_expired(session_created)
            )
            if row["revoked_at"] or session_revoked:
                # Grace only for a rotation revocation on a still-usable session; a
                # logout/family revocation sets s_revoked_at and never qualifies.
                if (
                    row["revoked_at"]
                    and row["replaced_by_hash"]
                    and session_usable
                    and within_rotation_grace(iso(row["revoked_at"]))
                ):
                    return RotationResult(
                        status="rotated_recently", user=user, user_id=user.id
                    )
                await self._revoke_all_in_conn(conn, user.id, at)
                return RotationResult(status="reuse_detected", user=user, user_id=user.id)
            if is_expired(iso(row["expires_at"])) or is_expired(session_expires):
                await self._revoke_all_in_conn(conn, user.id, at)
                return RotationResult(status="expired", user=user, user_id=user.id)
            if absolute_session_expired(session_created):
                await self._revoke_all_in_conn(conn, user.id, at)
                return RotationResult(status="expired", user=user, user_id=user.id)
            if not user.email_verified_at:
                # Leave the presented token untouched so repeated attempts stay 403 and
                # never look like reuse. Nothing is written in this transaction.
                return RotationResult(
                    status="unverified",
                    user=user,
                    session_id=row["session_id"],
                    user_id=user.id,
                )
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
        # r before s consistently, so every revocation path shares one lock order.
        await conn.execute(
            "UPDATE refresh_tokens SET revoked_at = %s WHERE user_id = %s AND revoked_at IS NULL",
            (stamp, user_id),
        )
        await conn.execute(
            "UPDATE auth_sessions SET revoked_at = %s WHERE user_id = %s AND revoked_at IS NULL",
            (stamp, user_id),
        )

    async def revoke_refresh_token(self, presented_hash: str, at: str) -> str | None:
        pool = await self._get_pool()
        async with db_connection(pool) as conn, conn.transaction():
            conn.row_factory = dict_row()
            # Lock order is always refresh_tokens (r) then auth_sessions (s), matching
            # rotate_refresh_token, so logout and refresh cannot deadlock or race.
            cur = await conn.execute(
                "SELECT session_id FROM refresh_tokens WHERE token_hash = %s FOR UPDATE",
                (presented_hash,),
            )
            row = await cur.fetchone()
            if not row:
                return None
            session_id = row["session_id"]
            # Includes the successor token when the presented one was already rotated.
            await conn.execute(
                "UPDATE refresh_tokens SET revoked_at = %s "
                "WHERE session_id = %s AND revoked_at IS NULL",
                (as_datetime(at), session_id),
            )
            await conn.execute(
                "UPDATE auth_sessions SET revoked_at = %s WHERE id = %s AND revoked_at IS NULL",
                (as_datetime(at), session_id),
            )
            return session_id

    async def revoke_session_family(self, session_id: str, at: str) -> None:
        pool = await self._get_pool()
        async with db_connection(pool) as conn, conn.transaction():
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
        async with db_connection(pool) as conn, conn.transaction():
            await self._revoke_all_in_conn(conn, user_id, at)

    async def list_sessions(self, user_id: str) -> list[SessionRecord]:
        pool = await self._get_pool()
        async with db_connection(pool) as conn:
            conn.row_factory = dict_row()
            cur = await conn.execute(
                "SELECT id, user_id, created_at, expires_at FROM auth_sessions "
                "WHERE user_id = %s AND revoked_at IS NULL AND expires_at > now() "
                "ORDER BY created_at",
                (user_id,),
            )
            rows = await cur.fetchall()
        return [
            SessionRecord(
                id=row["id"],
                user_id=row["user_id"],
                created_at=iso(row["created_at"]),
                expires_at=iso(row["expires_at"]),
            )
            for row in rows
            if not absolute_session_expired(iso(row["created_at"]))
        ]

    async def revoke_other_sessions(
        self, user_id: str, keep_session_id: str, at: str
    ) -> int:
        pool = await self._get_pool()
        async with db_connection(pool) as conn, conn.transaction():
            await conn.execute(
                "UPDATE refresh_tokens SET revoked_at = %s "
                "WHERE user_id = %s AND session_id <> %s AND revoked_at IS NULL",
                (as_datetime(at), user_id, keep_session_id),
            )
            cur = await conn.execute(
                "UPDATE auth_sessions SET revoked_at = %s "
                "WHERE user_id = %s AND id <> %s AND revoked_at IS NULL RETURNING id",
                (as_datetime(at), user_id, keep_session_id),
            )
            rows = await cur.fetchall()
        return len(rows)

    async def delete_user(self, user_id: str) -> None:
        pool = await self._get_pool()
        async with db_connection(pool) as conn:
            await conn.execute("DELETE FROM users WHERE id = %s", (user_id,))

    async def delete_user_if_no_documents(
        self, user_id: str, count_documents=None
    ) -> int:
        del count_documents  # PostgreSQL counts in the same transaction
        pool = await self._get_pool()
        async with db_connection(pool) as conn, conn.transaction():
            conn.row_factory = dict_row()
            # FOR UPDATE conflicts with the FOR KEY SHARE lock an upload's FK insert
            # takes on this row: an upload either commits before the count or fails
            # after the account is gone. No document can be committed afterwards.
            await conn.execute("SELECT id FROM users WHERE id = %s FOR UPDATE", (user_id,))
            cur = await conn.execute(
                "SELECT count(*) AS total FROM documents WHERE user_id = %s", (user_id,)
            )
            row = await cur.fetchone()
            remaining = int(row["total"]) if row else 0
            if remaining == 0:
                await conn.execute("DELETE FROM users WHERE id = %s", (user_id,))
        return remaining

    async def create_email_token(self, record: EmailTokenRecord) -> None:
        pool = await self._get_pool()
        async with db_connection(pool) as conn:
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
        async with db_connection(pool) as conn, conn.transaction():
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

    async def reset_password_with_token(
        self, token_hash: str, password_hash: str, at: str
    ) -> str | None:
        pool = await self._get_pool()
        async with db_connection(pool) as conn, conn.transaction():
            conn.row_factory = dict_row()
            # FOR UPDATE serialises concurrent attempts: the loser blocks here, then sees
            # consumed_at set and returns None instead of resetting the password twice.
            cur = await conn.execute(
                "SELECT user_id, expires_at, consumed_at FROM email_tokens "
                "WHERE token_hash = %s AND kind = 'password_reset' FOR UPDATE",
                (token_hash,),
            )
            row = await cur.fetchone()
            if not row or row["consumed_at"] or is_expired(iso(row["expires_at"])):
                return None
            stamp = as_datetime(at)
            # One transaction: token consumption, password hash and every session/refresh
            # revocation commit together or roll back together.
            await conn.execute(
                "UPDATE email_tokens SET consumed_at = %s WHERE token_hash = %s",
                (stamp, token_hash),
            )
            await conn.execute(
                "UPDATE users SET password_hash = %s WHERE id = %s",
                (password_hash, row["user_id"]),
            )
            # Keep the shared refresh_tokens -> auth_sessions lock order.
            await conn.execute(
                "UPDATE refresh_tokens SET revoked_at = %s "
                "WHERE user_id = %s AND revoked_at IS NULL",
                (stamp, row["user_id"]),
            )
            await conn.execute(
                "UPDATE auth_sessions SET revoked_at = %s "
                "WHERE user_id = %s AND revoked_at IS NULL",
                (stamp, row["user_id"]),
            )
            return row["user_id"]

    async def verify_email_with_token(self, token_hash: str, at: str) -> str | None:
        pool = await self._get_pool()
        async with db_connection(pool) as conn, conn.transaction():
            conn.row_factory = dict_row()
            cur = await conn.execute(
                "SELECT user_id, expires_at, consumed_at FROM email_tokens "
                "WHERE token_hash = %s AND kind = 'verify_email' FOR UPDATE",
                (token_hash,),
            )
            row = await cur.fetchone()
            if not row or row["consumed_at"] or is_expired(iso(row["expires_at"])):
                return None
            stamp = as_datetime(at)
            await conn.execute(
                "UPDATE email_tokens SET consumed_at = %s WHERE token_hash = %s",
                (stamp, token_hash),
            )
            await conn.execute(
                "UPDATE users SET email_verified_at = COALESCE(email_verified_at, %s) "
                "WHERE id = %s",
                (stamp, row["user_id"]),
            )
            return row["user_id"]

    async def delete_email_tokens(self, user_id: str, kind: str) -> None:
        pool = await self._get_pool()
        async with db_connection(pool) as conn:
            await conn.execute(
                "DELETE FROM email_tokens WHERE user_id = %s AND kind = %s AND consumed_at IS NULL",
                (user_id, kind),
            )

    @staticmethod
    def _mfa(row: dict) -> MfaRecord:
        return MfaRecord(
            user_id=row["user_id"],
            secret_encrypted=row["secret_encrypted"],
            enabled_at=iso(row["enabled_at"]),
            last_used_step=row["last_used_step"],
            created_at=iso(row["created_at"]),
            updated_at=iso(row["updated_at"]),
        )

    async def get_mfa(self, user_id: str) -> MfaRecord | None:
        pool = await self._get_pool()
        async with db_connection(pool) as conn:
            conn.row_factory = dict_row()
            cur = await conn.execute("SELECT * FROM user_mfa WHERE user_id = %s", (user_id,))
            row = await cur.fetchone()
        return self._mfa(row) if row else None

    async def upsert_mfa(self, record: MfaRecord) -> None:
        pool = await self._get_pool()
        async with db_connection(pool) as conn:
            await conn.execute(
                "INSERT INTO user_mfa (user_id, secret_encrypted, enabled_at, last_used_step, created_at, updated_at) "
                "VALUES (%s, %s, NULL, NULL, %s, %s) "
                "ON CONFLICT (user_id) DO UPDATE SET secret_encrypted = EXCLUDED.secret_encrypted, "
                "enabled_at = NULL, last_used_step = NULL, updated_at = EXCLUDED.updated_at",
                (
                    record.user_id,
                    record.secret_encrypted,
                    as_datetime(record.created_at),
                    as_datetime(record.updated_at),
                ),
            )

    async def enable_mfa(self, user_id: str, at: str, step: int) -> bool:
        pool = await self._get_pool()
        async with db_connection(pool) as conn:
            cur = await conn.execute(
                "UPDATE user_mfa SET enabled_at = %s, last_used_step = %s, updated_at = %s "
                "WHERE user_id = %s AND enabled_at IS NULL",
                (as_datetime(at), step, as_datetime(at), user_id),
            )
        return cur.rowcount == 1

    async def consume_mfa_step(self, user_id: str, step: int) -> bool:
        pool = await self._get_pool()
        async with db_connection(pool) as conn:
            cur = await conn.execute(
                "UPDATE user_mfa SET last_used_step = %s, updated_at = now() "
                "WHERE user_id = %s AND enabled_at IS NOT NULL "
                "AND (last_used_step IS NULL OR last_used_step < %s)",
                (step, user_id, step),
            )
        return cur.rowcount == 1

    async def delete_mfa(self, user_id: str) -> None:
        pool = await self._get_pool()
        async with db_connection(pool) as conn, conn.transaction():
            await conn.execute(
                "DELETE FROM mfa_recovery_codes WHERE user_id = %s", (user_id,)
            )
            await conn.execute("DELETE FROM user_mfa WHERE user_id = %s", (user_id,))

    async def replace_mfa_recovery_codes(
        self, user_id: str, code_hashes: list[str], at: str
    ) -> None:
        pool = await self._get_pool()
        stamp = as_datetime(at)
        async with db_connection(pool) as conn, conn.transaction():
            await conn.execute(
                "DELETE FROM mfa_recovery_codes WHERE user_id = %s", (user_id,)
            )
            for code_hash in code_hashes:
                await conn.execute(
                    "INSERT INTO mfa_recovery_codes (code_hash, user_id, created_at) "
                    "VALUES (%s, %s, %s)",
                    (code_hash, user_id, stamp),
                )

    async def count_mfa_recovery_codes(self, user_id: str) -> int:
        pool = await self._get_pool()
        async with db_connection(pool) as conn:
            conn.row_factory = dict_row()
            cur = await conn.execute(
                "SELECT count(*) AS total FROM mfa_recovery_codes "
                "WHERE user_id = %s AND used_at IS NULL",
                (user_id,),
            )
            row = await cur.fetchone()
        return int(row["total"]) if row else 0

    async def consume_mfa_recovery_code(self, user_id: str, code_hash: str, at: str) -> str:
        pool = await self._get_pool()
        stamp = as_datetime(at)
        async with db_connection(pool) as conn, conn.transaction():
            conn.row_factory = dict_row()
            mfa_cur = await conn.execute(
                "SELECT enabled_at FROM user_mfa WHERE user_id = %s FOR UPDATE",
                (user_id,),
            )
            mfa_row = await mfa_cur.fetchone()
            if not mfa_row or mfa_row["enabled_at"] is None:
                return "mfa_not_enabled"
            code_cur = await conn.execute(
                "SELECT user_id, used_at FROM mfa_recovery_codes "
                "WHERE code_hash = %s FOR UPDATE",
                (code_hash,),
            )
            code_row = await code_cur.fetchone()
            if not code_row or code_row["user_id"] != user_id:
                return "invalid"
            if code_row["used_at"] is not None:
                return "already_used"
            await conn.execute(
                "UPDATE mfa_recovery_codes SET used_at = %s WHERE code_hash = %s",
                (stamp, code_hash),
            )
            await conn.execute("DELETE FROM user_mfa WHERE user_id = %s", (user_id,))
            await conn.execute(
                "DELETE FROM mfa_recovery_codes "
                "WHERE user_id = %s AND code_hash <> %s AND used_at IS NULL",
                (user_id, code_hash),
            )
            await self._revoke_all_in_conn(conn, user_id, at)
            return "ok"

    async def ping(self) -> None:
        pool = await self._get_pool()
        async with db_connection(pool) as conn:
            await conn.execute("SELECT 1")

    async def check_schema(self) -> bool:
        """Read-only: verify the auth schema required by migrations and queries.

        This checks the tables' columns, named indexes, primary/unique keys,
        and foreign-key relationships from `001_auth.sql`. It never creates or
        repairs schema.
        """
        pool = await self._get_pool()
        async with db_connection(pool) as conn:
            conn.row_factory = dict_row()
            columns_cur = await conn.execute(
                "SELECT table_name, column_name "
                "FROM information_schema.columns "
                "WHERE table_schema = 'public' "
                "AND table_name IN ('users', 'auth_sessions', 'refresh_tokens', 'email_tokens', 'user_mfa', 'mfa_recovery_codes')"
            )
            found_columns = {
                (row["table_name"], row["column_name"])
                for row in await columns_cur.fetchall()
            }
            if not self._REQUIRED_COLUMNS.issubset(found_columns):
                return False

            indexes_cur = await conn.execute(
                "SELECT indexname FROM pg_indexes "
                "WHERE schemaname = 'public' "
                "AND indexname IN ("
                "'auth_sessions_user_idx', "
                "'refresh_tokens_user_idx', "
                "'refresh_tokens_session_idx', "
                "'refresh_tokens_family_idx', "
                "'email_tokens_user_kind_idx', "
                "'mfa_recovery_codes_user_idx')"
            )
            found_indexes = {
                row["indexname"] for row in await indexes_cur.fetchall()
            }
            if not self._REQUIRED_INDEXES.issubset(found_indexes):
                return False

            keys_cur = await conn.execute(
                "SELECT tc.table_name AS table_name, "
                "kcu.column_name AS column_name, "
                "tc.constraint_type AS constraint_type, "
                "ccu.table_name AS referenced_table_name, "
                "ccu.column_name AS referenced_column_name "
                "FROM information_schema.table_constraints AS tc "
                "JOIN information_schema.key_column_usage AS kcu "
                "ON kcu.constraint_catalog = tc.constraint_catalog "
                "AND kcu.constraint_schema = tc.constraint_schema "
                "AND kcu.constraint_name = tc.constraint_name "
                "LEFT JOIN information_schema.constraint_column_usage AS ccu "
                "ON ccu.constraint_catalog = tc.constraint_catalog "
                "AND ccu.constraint_schema = tc.constraint_schema "
                "AND ccu.constraint_name = tc.constraint_name "
                "WHERE tc.table_schema = 'public' "
                "AND tc.table_name IN ('users', 'auth_sessions', 'refresh_tokens', 'email_tokens', 'user_mfa', 'mfa_recovery_codes')"
            )
            found_constraints = set()
            for row in await keys_cur.fetchall():
                constraint_type = row["constraint_type"]
                if constraint_type == "FOREIGN KEY":
                    found_constraints.add(
                        (
                            row["table_name"],
                            row["column_name"],
                            constraint_type,
                            row["referenced_table_name"],
                            row["referenced_column_name"],
                        )
                    )
                else:
                    found_constraints.add(
                        (
                            row["table_name"],
                            row["column_name"],
                            constraint_type,
                            None,
                            None,
                        )
                    )
            return self._REQUIRED_CONSTRAINTS.issubset(found_constraints)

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
        try:
            validate_runtime_database_url(dsn, is_production=settings.is_production)
        except MigrationError as exc:
            raise AppError(503, "DATABASE_NOT_CONFIGURED", str(exc)) from None
        return PostgresAuthRepository(
            dsn, resolve_migration_dsn(settings), is_production=settings.is_production
        )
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
