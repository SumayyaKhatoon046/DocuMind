"""Document ownership records.

The signed registry keeps the Day 1 document state, while this repository is the
authoritative ownership record used before any storage read/delete. Development uses a
process-local implementation; production always uses PostgreSQL.
"""
import asyncio
from dataclasses import dataclass
from typing import Literal, Protocol

from app.auth.repository import as_datetime, dict_row, iso
from app.config import Settings, get_settings, is_placeholder_database_url
from app.errors import AppError
from app.migrations import resolve_migration_dsn, run_migrations, validate_migration_database_url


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
    """True only when the record exists and belongs to this session (and user)."""
    return (
        record is not None
        and record.session_id == session_id
        and (user_id is None or record.user_id == user_id)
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

    async def ping(self) -> None: ...

    async def close(self) -> None: ...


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
                if record.session_id == session_id
                and (user_id is None or record.user_id == user_id)
            ]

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

    async def ping(self) -> None:
        return None

    async def close(self) -> None:
        return None


class PostgresDocumentRepository:
    def __init__(self, dsn: str, migration_dsn: str) -> None:
        self._dsn = dsn
        # Migrations always use the direct endpoint and never fall back to the pooled DSN.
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
        async with pool.connection() as conn:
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
        async with pool.connection() as conn:
            conn.row_factory = dict_row()
            cur = await conn.execute(
                "SELECT * FROM documents WHERE id = %s AND session_id = %s AND user_id = %s",
                (document_id, session_id, user_id),
            )
            row = await cur.fetchone()
        return self._record(row) if row else None

    async def list(self, session_id: str, user_id: str | None) -> list[DocumentRecord]:
        pool = await self._get_pool()
        async with pool.connection() as conn:
            conn.row_factory = dict_row()
            cur = await conn.execute(
                "SELECT * FROM documents WHERE session_id = %s AND user_id = %s ORDER BY created_at",
                (session_id, user_id),
            )
            rows = await cur.fetchall()
        return [self._record(row) for row in rows]

    async def delete(
        self, session_id: str, document_id: str, user_id: str | None
    ) -> DocumentRecord | None:
        pool = await self._get_pool()
        async with pool.connection() as conn, conn.transaction():
            conn.row_factory = dict_row()
            cur = await conn.execute(
                "DELETE FROM documents WHERE id = %s AND session_id = %s AND user_id = %s RETURNING *",
                (document_id, session_id, user_id),
            )
            row = await cur.fetchone()
        return self._record(row) if row else None

    async def ping(self) -> None:
        pool = await self._get_pool()
        async with pool.connection() as conn:
            await conn.execute("SELECT 1")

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
        return PostgresDocumentRepository(dsn, resolve_migration_dsn(settings))
    if dsn and not is_placeholder_database_url(dsn):
        return PostgresDocumentRepository(dsn, resolve_migration_dsn(settings))
    return MemoryDocumentRepository()


async def get_document_repository(request) -> DocumentRepository:
    repository = getattr(request.app.state, "document_repository", None)
    if repository is None:
        repository = build_document_repository()
        request.app.state.document_repository = repository
    return repository
