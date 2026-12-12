"""Document ownership records.

The signed registry keeps the Day 1 document state, while this repository is the
authoritative ownership record used before any storage read/delete. Development uses a
process-local implementation; production always uses PostgreSQL.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from typing import Literal, Protocol

from app.auth.repository import as_datetime, dict_row, iso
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


@dataclass(frozen=True)
class DocumentRecord:
    document_id: str
    session_id: str
    user_id: str | None
    filename: str
    file_type: Literal["pdf", "docx"]
    size_bytes: int
    object_key: str
    status: str
    created_at: str


def _not_found() -> AppError:
    # Never distinguish "missing" from "belongs to another user".
    return AppError(404, "DOCUMENT_NOT_FOUND", "Document not found.")


def _visible(record: DocumentRecord | None, session_id: str, user_id: str | None) -> bool:
    """True only when the record exists and belongs to this session and owner.

    Ownership is strict equality: an anonymous caller (``user_id=None``) only matches an
    anonymous record (``None == None``) and can never see a signed-in user's document.
    """
    return (
        record is not None
        and record.session_id == session_id
        and record.user_id == user_id
    )


class DocumentRepository(Protocol):
    async def create(self, record: DocumentRecord) -> None: ...

    async def get(
        self, session_id: str, document_id: str, user_id: str | None
    ) -> DocumentRecord | None: ...

    async def list(self, session_id: str, user_id: str | None) -> list[DocumentRecord]: ...

    async def delete(
        self, session_id: str, document_id: str, user_id: str | None
    ) -> DocumentRecord | None: ...

    async def update_status(
        self,
        session_id: str,
        document_id: str,
        user_id: str | None,
        *,
        status: str,
        error_code: str | None = None,
        error: str | None = None,
        page_count: int | None = None,
        chunk_count: int | None = None,
        updated_at: str,
    ) -> None: ...

    async def list_for_user(self, user_id: str | None) -> list[DocumentRecord]:
        """Every document owned by ``user_id`` across all of their login sessions.

        This is an authenticated-owner query only. ``None`` is rejected with
        ``ValueError``: anonymous callers are session-scoped and must never enumerate
        documents across sessions.
        """
        ...

    async def get_for_user(
        self, user_id: str | None, document_id: str
    ) -> DocumentRecord | None:
        """One document owned by ``user_id``, regardless of the session that uploaded it.

        Authenticated-owner query only; ``None`` is rejected with ``ValueError``.
        """
        ...

    async def confirm_row(
        self,
        session_id: str,
        document_id: str,
        user_id: str | None,
        *,
        lock_timeout_seconds: float,
    ) -> DocumentRecord | None: ...

    async def count_for_user(self, user_id: str) -> int:
        """Count a user's documents. ``None`` is rejected with ``ValueError``."""
        ...

    async def ping(self) -> None: ...

    async def check_schema(self) -> bool:
        """Read-only readiness check: the documents table exists. Never creates it."""
        ...

    async def close(self) -> None: ...


def _user_clause(user_id: str | None) -> tuple[str, tuple]:
    """SQL owner predicate. NULL must use IS NULL, never ``= NULL`` (which matches nothing)."""
    if user_id is None:
        return "user_id IS NULL", ()
    return "user_id = %s", (user_id,)


def _require_owner(user_id: str | None, operation: str) -> None:
    """Reject cross-session anonymous lookups on authenticated-owner queries.

    Anonymous callers are identified by their session only; allowing ``None`` here would
    turn a per-user query into "every anonymous document in every session".
    """
    if user_id is None:
        raise ValueError(f"{operation} requires an authenticated user id")


class MemoryDocumentRepository:
    """Development/tests only. Never selected in production."""

    def __init__(self) -> None:
        self._records: dict[str, DocumentRecord] = {}
        self._lock = asyncio.Lock()

    def seed(self, record: DocumentRecord) -> None:
        self._records[record.document_id] = record

    async def create(self, record: DocumentRecord) -> None:
        async with self._lock:
            self._records[record.document_id] = record

    async def get(
        self, session_id: str, document_id: str, user_id: str | None
    ) -> DocumentRecord | None:
        async with self._lock:
            record = self._records.get(document_id)
        return record if _visible(record, session_id, user_id) else None

    async def list(self, session_id: str, user_id: str | None) -> list[DocumentRecord]:
        async with self._lock:
            return [
                record
                for record in self._records.values()
                if record.session_id == session_id and record.user_id == user_id
            ]

    async def list_for_user(self, user_id: str | None) -> list[DocumentRecord]:
        _require_owner(user_id, "list_for_user")
        async with self._lock:
            return [
                record for record in self._records.values() if record.user_id == user_id
            ]

    async def get_for_user(
        self, user_id: str | None, document_id: str
    ) -> DocumentRecord | None:
        _require_owner(user_id, "get_for_user")
        async with self._lock:
            record = self._records.get(document_id)
        return record if record is not None and record.user_id == user_id else None

    async def delete(
        self, session_id: str, document_id: str, user_id: str | None
    ) -> DocumentRecord | None:
        # Inspect and remove under the same lock. Never call get() from here: get() takes
        # this lock too, and asyncio.Lock is not re-entrant (that deadlocked every delete).
        async with self._lock:
            record = self._records.get(document_id)
            if not _visible(record, session_id, user_id):
                return None
            self._records.pop(document_id, None)
            return record

    async def update_status(
        self,
        session_id: str,
        document_id: str,
        user_id: str | None,
        *,
        status: str,
        error_code: str | None = None,
        error: str | None = None,
        page_count: int | None = None,
        chunk_count: int | None = None,
        updated_at: str,
    ) -> None:
        del page_count, chunk_count, updated_at
        async with self._lock:
            record = self._records.get(document_id)
            if _visible(record, session_id, user_id):
                self._records[document_id] = replace(record, status=status)

    async def confirm_row(
        self,
        session_id: str,
        document_id: str,
        user_id: str | None,
        *,
        lock_timeout_seconds: float,
    ) -> DocumentRecord | None:
        # The in-process lock is this repository's equivalent of SELECT ... FOR UPDATE.
        del lock_timeout_seconds
        async with self._lock:
            record = self._records.get(document_id)
        return record if _visible(record, session_id, user_id) else None

    async def count_for_user(self, user_id: str) -> int:
        _require_owner(user_id, "count_for_user")
        async with self._lock:
            return sum(1 for record in self._records.values() if record.user_id == user_id)

    async def ping(self) -> None:
        return None

    async def check_schema(self) -> bool:
        return True

    async def close(self) -> None:
        return None


class PostgresDocumentRepository:
    _REQUIRED_COLUMNS = frozenset(
        {
            ("documents", "id"),
            ("documents", "user_id"),
            ("documents", "session_id"),
            ("documents", "filename"),
            ("documents", "file_type"),
            ("documents", "size_bytes"),
            ("documents", "status"),
            ("documents", "error_code"),
            ("documents", "error"),
            ("documents", "page_count"),
            ("documents", "chunk_count"),
            ("documents", "object_key"),
            ("documents", "created_at"),
            ("documents", "updated_at"),
        }
    )
    _REQUIRED_INDEXES = frozenset(
        {
            "documents_user_idx",
            "documents_session_idx",
            "documents_object_key_idx",
        }
    )
    _REQUIRED_CONSTRAINTS = frozenset(
        {
            ("documents", "id", "PRIMARY KEY", None, None),
            ("documents", "user_id", "FOREIGN KEY", "users", "id"),
            (
                "documents",
                "session_id",
                "FOREIGN KEY",
                "auth_sessions",
                "id",
            ),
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
        # Migrations always use the direct endpoint and never fall back to the pooled DSN.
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
                        # Idempotent pool initialisation only; see app/db_resilience.py.
                        # Migrations are NEVER run here: they are an explicit operator
                        # step (scripts/migrate.py).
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
    def _record(row: dict) -> DocumentRecord:
        return DocumentRecord(
            document_id=row["id"],
            session_id=row["session_id"],
            user_id=row["user_id"],
            filename=row["filename"],
            file_type=row["file_type"],
            size_bytes=int(row["size_bytes"]),
            object_key=row["object_key"],
            status=row["status"],
            created_at=iso(row["created_at"]) or "",
        )

    async def create(self, record: DocumentRecord) -> None:
        pool = await self._get_pool()
        async with db_connection(pool) as conn:
            await conn.execute(
                "INSERT INTO documents "
                "(id, user_id, session_id, filename, file_type, size_bytes, status, object_key, "
                "created_at, updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    record.document_id,
                    record.user_id,
                    record.session_id,
                    record.filename,
                    record.file_type,
                    record.size_bytes,
                    record.status,
                    record.object_key,
                    as_datetime(record.created_at),
                    as_datetime(record.created_at),
                ),
            )

    async def get(
        self, session_id: str, document_id: str, user_id: str | None
    ) -> DocumentRecord | None:
        pool = await self._get_pool()
        owner_sql, owner_params = _user_clause(user_id)
        async with db_connection(pool) as conn:
            conn.row_factory = dict_row()
            cur = await conn.execute(
                f"SELECT * FROM documents WHERE id = %s AND session_id = %s AND {owner_sql}",
                (document_id, session_id, *owner_params),
            )
            row = await cur.fetchone()
        return self._record(row) if row else None

    async def update_status(
        self,
        session_id: str,
        document_id: str,
        user_id: str | None,
        *,
        status: str,
        error_code: str | None = None,
        error: str | None = None,
        page_count: int | None = None,
        chunk_count: int | None = None,
        updated_at: str,
    ) -> None:
        pool = await self._get_pool()
        owner_sql, owner_params = _user_clause(user_id)
        async with db_connection(pool) as conn:
            await conn.execute(
                f"UPDATE documents SET status = %s, error_code = %s, error = %s, "
                "page_count = COALESCE(%s, page_count), "
                "chunk_count = COALESCE(%s, chunk_count), "
                f"updated_at = %s WHERE id = %s AND session_id = %s AND {owner_sql}",
                (
                    status,
                    error_code,
                    error,
                    page_count,
                    chunk_count,
                    as_datetime(updated_at),
                    document_id,
                    session_id,
                    *owner_params,
                ),
            )

    async def list(self, session_id: str, user_id: str | None) -> list[DocumentRecord]:
        pool = await self._get_pool()
        owner_sql, owner_params = _user_clause(user_id)
        async with db_connection(pool) as conn:
            conn.row_factory = dict_row()
            cur = await conn.execute(
                f"SELECT * FROM documents WHERE session_id = %s AND {owner_sql} "
                "ORDER BY created_at",
                (session_id, *owner_params),
            )
            rows = await cur.fetchall()
        return [self._record(row) for row in rows]

    async def list_for_user(self, user_id: str | None) -> list[DocumentRecord]:
        _require_owner(user_id, "list_for_user")
        pool = await self._get_pool()
        owner_sql, owner_params = _user_clause(user_id)
        async with db_connection(pool) as conn:
            conn.row_factory = dict_row()
            cur = await conn.execute(
                f"SELECT * FROM documents WHERE {owner_sql} ORDER BY created_at",
                owner_params,
            )
            rows = await cur.fetchall()
        return [self._record(row) for row in rows]

    async def get_for_user(
        self, user_id: str | None, document_id: str
    ) -> DocumentRecord | None:
        _require_owner(user_id, "get_for_user")
        pool = await self._get_pool()
        owner_sql, owner_params = _user_clause(user_id)
        async with db_connection(pool) as conn:
            conn.row_factory = dict_row()
            cur = await conn.execute(
                f"SELECT * FROM documents WHERE id = %s AND {owner_sql}",
                (document_id, *owner_params),
            )
            row = await cur.fetchone()
        return self._record(row) if row else None

    async def delete(
        self, session_id: str, document_id: str, user_id: str | None
    ) -> DocumentRecord | None:
        pool = await self._get_pool()
        owner_sql, owner_params = _user_clause(user_id)
        async with db_connection(pool) as conn, conn.transaction():
            conn.row_factory = dict_row()
            cur = await conn.execute(
                f"DELETE FROM documents WHERE id = %s AND session_id = %s AND {owner_sql} "
                "RETURNING *",
                (document_id, session_id, *owner_params),
            )
            row = await cur.fetchone()
        return self._record(row) if row else None

    async def confirm_row(
        self,
        session_id: str,
        document_id: str,
        user_id: str | None,
        *,
        lock_timeout_seconds: float,
    ) -> DocumentRecord | None:
        """Read one ownership row under a bounded row lock.

        ``FOR UPDATE`` waits for an in-flight DELETE on the same row to commit or roll
        back, so the answer is the DB's final truth, not a stale snapshot. Both timeouts
        bound that wait: a stuck transaction raises instead of hanging the deletion
        barrier forever.
        """
        pool = await self._get_pool()
        timeout_ms = max(1, int(lock_timeout_seconds * 1000))
        owner_sql, owner_params = _user_clause(user_id)
        async with db_connection(pool, timeout=lock_timeout_seconds) as conn:
            conn.row_factory = dict_row()
            async with conn.transaction():
                # SET LOCAL does not accept bind parameters; set_config(..., true) does.
                await conn.execute(
                    "SELECT set_config('lock_timeout', %s, true)", (f"{timeout_ms}ms",)
                )
                await conn.execute(
                    "SELECT set_config('statement_timeout', %s, true)", (f"{timeout_ms}ms",)
                )
                cur = await conn.execute(
                    f"SELECT * FROM documents WHERE id = %s AND session_id = %s "
                    f"AND {owner_sql} FOR UPDATE",
                    (document_id, session_id, *owner_params),
                )
                row = await cur.fetchone()
        return self._record(row) if row else None

    async def count_for_user(self, user_id: str) -> int:
        _require_owner(user_id, "count_for_user")
        pool = await self._get_pool()
        owner_sql, owner_params = _user_clause(user_id)
        async with db_connection(pool) as conn:
            conn.row_factory = dict_row()
            cur = await conn.execute(
                f"SELECT count(*) AS total FROM documents WHERE {owner_sql}",
                owner_params,
            )
            row = await cur.fetchone()
        return int(row["total"]) if row else 0

    async def ping(self) -> None:
        pool = await self._get_pool()
        async with db_connection(pool) as conn:
            await conn.execute("SELECT 1")

    async def check_schema(self) -> bool:
        """Read-only: verify the document schema required by migrations/queries.

        This checks `documents` columns, named indexes (including the unique
        object-key index), its primary key, and its foreign-key relationships
        from `002_documents.sql`. It never creates or repairs schema.
        """
        pool = await self._get_pool()
        async with db_connection(pool) as conn:
            conn.row_factory = dict_row()
            columns_cur = await conn.execute(
                "SELECT table_name, column_name "
                "FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'documents'"
            )
            found_columns = {
                (row["table_name"], row["column_name"])
                for row in await columns_cur.fetchall()
            }
            if not self._REQUIRED_COLUMNS.issubset(found_columns):
                return False

            indexes_cur = await conn.execute(
                "SELECT indexname, indexdef FROM pg_indexes "
                "WHERE schemaname = 'public' "
                "AND indexname IN ("
                "'documents_user_idx', "
                "'documents_session_idx', "
                "'documents_object_key_idx')"
            )
            found_indexes = {
                row["indexname"]: (row["indexdef"] or "").upper()
                for row in await indexes_cur.fetchall()
            }
            if not self._REQUIRED_INDEXES.issubset(found_indexes):
                return False
            if "UNIQUE" not in found_indexes["documents_object_key_idx"]:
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
                "WHERE tc.table_schema = 'public' AND tc.table_name = 'documents'"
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


def build_document_repository(settings: Settings | None = None) -> DocumentRepository:
    settings = settings or get_settings()
    dsn = settings.database_url.strip()
    if settings.is_production:
        if is_placeholder_database_url(dsn):
            raise AppError(
                503,
                "DATABASE_NOT_CONFIGURED",
                "DATABASE_URL is required in production. In-memory storage is never used in production.",
            )
        try:
            validate_runtime_database_url(dsn, is_production=True)
        except MigrationError as exc:
            raise AppError(503, "DATABASE_NOT_CONFIGURED", str(exc)) from None
        return PostgresDocumentRepository(
            dsn, resolve_migration_dsn(settings), is_production=True
        )
    if dsn:
        # Match the auth builder: a placeholder must never silently select the
        # process-local store, in development or production.
        if is_placeholder_database_url(dsn):
            raise AppError(
                503,
                "DATABASE_NOT_CONFIGURED",
                "DATABASE_URL is still a placeholder. The administrator must set a real connection string.",
            )
        try:
            validate_runtime_database_url(dsn, is_production=False)
        except MigrationError as exc:
            raise AppError(503, "DATABASE_NOT_CONFIGURED", str(exc)) from None
        return PostgresDocumentRepository(
            dsn, resolve_migration_dsn(settings), is_production=False
        )
    return MemoryDocumentRepository()


async def get_document_repository(request) -> DocumentRepository:
    repository = getattr(request.app.state, "document_repository", None)
    if repository is None:
        repository = build_document_repository()
        request.app.state.document_repository = repository
    return repository
