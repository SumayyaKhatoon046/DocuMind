"""Focused tests for the DB confirmation protocol (Group B, Task 2). No database is needed."""
import asyncio
import uuid

import pytest

from app.services.document_repo import (
    DocumentRecord,
    MemoryDocumentRepository,
    PostgresDocumentRepository,
    _user_clause,
)

LOCAL_DSN = "postgresql://user:pass@localhost:5432/documind?sslmode=disable"


class _Cursor:
    async def fetchone(self):
        return None

    async def fetchall(self):
        return []


class _Transaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeConnection:
    """Captures SQL + bound parameters; returns no rows so no psycopg row parsing runs."""

    def __init__(self):
        self.statements: list[tuple[str, tuple]] = []
        self.row_factory = None

    async def execute(self, sql, params=None):
        self.statements.append((sql, params))
        return _Cursor()

    def transaction(self):
        return _Transaction()


class _FakePool:
    def __init__(self, connection):
        self._connection = connection

    def connection(self, **_kwargs):
        connection = self._connection

        class _Manager:
            async def __aenter__(self):
                return connection

            async def __aexit__(self, *exc):
                return False

        return _Manager()


def _postgres_repo(connection):
    repo = PostgresDocumentRepository(LOCAL_DSN, LOCAL_DSN)
    async def fake_pool():
        return _FakePool(connection)
    repo._get_pool = fake_pool
    return repo


def _record(*, session_id: str, document_id: str, user_id: str | None) -> DocumentRecord:
    return DocumentRecord(
        document_id=document_id,
        session_id=session_id,
        user_id=user_id,
        filename="a.pdf",
        file_type="pdf",
        size_bytes=9,
        object_key=f"documents/{document_id}/upload.pdf",
        status="ready",
        created_at="2026-01-01T00:00:00+00:00",
    )


def test_user_clause_never_compares_null_with_equality():
    assert _user_clause(None) == ("user_id IS NULL", ())
    assert _user_clause("user-1") == ("user_id = %s", ("user-1",))


def test_memory_confirm_row_is_owner_scoped():
    session_id, document_id, user_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    repo = MemoryDocumentRepository()
    record = _record(session_id=session_id, document_id=document_id, user_id=user_id)
    repo.seed(record)

    assert (
        asyncio.run(
            repo.confirm_row(session_id, document_id, user_id, lock_timeout_seconds=1.0)
        )
        == record
    )
    assert (
        asyncio.run(
            repo.confirm_row(
                str(uuid.uuid4()), document_id, user_id, lock_timeout_seconds=1.0
            )
        )
        is None
    )
    assert (
        asyncio.run(
            repo.confirm_row(
                session_id, document_id, str(uuid.uuid4()), lock_timeout_seconds=1.0
            )
        )
        is None
    )


def test_memory_confirm_row_handles_nullable_user():
    session_id, document_id = str(uuid.uuid4()), str(uuid.uuid4())
    repo = MemoryDocumentRepository()
    record = _record(session_id=session_id, document_id=document_id, user_id=None)
    repo.seed(record)

    assert (
        asyncio.run(repo.confirm_row(session_id, document_id, None, lock_timeout_seconds=1.0))
        == record
    )
    assert (
        asyncio.run(
            repo.confirm_row(
                session_id, document_id, str(uuid.uuid4()), lock_timeout_seconds=1.0
            )
        )
        is None
    )


# -------------------------------------------------------------- Task 2: NULL-owner safety
def test_memory_anonymous_and_authenticated_records_never_cross():
    session_id = str(uuid.uuid4())
    anon = _record(
        session_id=session_id, document_id=str(uuid.uuid4()), user_id=None
    )
    owned = _record(
        session_id=session_id, document_id=str(uuid.uuid4()), user_id="user-1"
    )
    repo = MemoryDocumentRepository()
    repo.seed(anon)
    repo.seed(owned)

    assert asyncio.run(repo.get(session_id, anon.document_id, None)) == anon
    assert asyncio.run(repo.get(session_id, owned.document_id, None)) is None
    assert asyncio.run(repo.get(session_id, anon.document_id, "user-1")) is None
    assert asyncio.run(repo.get(session_id, owned.document_id, "user-1")) == owned

    assert [r.document_id for r in asyncio.run(repo.list(session_id, None))] == [
        anon.document_id
    ]
    assert [r.document_id for r in asyncio.run(repo.list(session_id, "user-1"))] == [
        owned.document_id
    ]

    # Deleting with the wrong owner leaves the other record untouched.
    assert asyncio.run(repo.delete(session_id, owned.document_id, None)) is None
    assert asyncio.run(repo.get(session_id, owned.document_id, "user-1")) == owned
    assert asyncio.run(repo.delete(session_id, owned.document_id, "user-1")) == owned
    assert asyncio.run(repo.get(session_id, owned.document_id, "user-1")) is None
    assert asyncio.run(repo.get(session_id, anon.document_id, None)) == anon


def test_memory_list_and_get_for_user_are_owner_and_session_scoped():
    user_one, user_two = "user-1", "user-2"
    session_a, session_b = str(uuid.uuid4()), str(uuid.uuid4())
    first = _record(
        session_id=session_a, document_id=str(uuid.uuid4()), user_id=user_one
    )
    second = _record(
        session_id=session_b, document_id=str(uuid.uuid4()), user_id=user_one
    )
    other = _record(
        session_id=session_a, document_id=str(uuid.uuid4()), user_id=user_two
    )
    anonymous = _record(
        session_id=session_a, document_id=str(uuid.uuid4()), user_id=None
    )
    repo = MemoryDocumentRepository()
    for record in (first, second, other, anonymous):
        repo.seed(record)

    assert {r.document_id for r in asyncio.run(repo.list_for_user(user_one))} == {
        first.document_id,
        second.document_id,
    }
    assert {r.document_id for r in asyncio.run(repo.list_for_user(user_two))} == {
        other.document_id
    }
    assert asyncio.run(repo.get_for_user(user_one, first.document_id)) == first
    assert asyncio.run(repo.get_for_user(user_one, second.document_id)) == second
    assert asyncio.run(repo.get_for_user(user_one, other.document_id)) is None
    assert asyncio.run(repo.get_for_user(user_two, first.document_id)) is None
    assert asyncio.run(repo.get_for_user(user_two, other.document_id)) == other
    assert asyncio.run(repo.count_for_user(user_one)) == 2
    assert asyncio.run(repo.count_for_user(user_two)) == 1


def test_owner_scoped_queries_reject_anonymous_none():
    memory = MemoryDocumentRepository()
    postgres = _postgres_repo(_FakeConnection())

    for repo in (memory, postgres):
        with pytest.raises(ValueError):
            asyncio.run(repo.list_for_user(None))
        with pytest.raises(ValueError):
            asyncio.run(repo.get_for_user(None, str(uuid.uuid4())))
        with pytest.raises(ValueError):
            asyncio.run(repo.count_for_user(None))


def test_postgres_anonymous_queries_use_is_null_and_keep_parameter_order():
    connection = _FakeConnection()
    repo = _postgres_repo(connection)

    asyncio.run(repo.get("sess-1", "doc-1", None))
    sql, params = connection.statements[-1]
    assert "user_id IS NULL" in sql
    assert params == ("doc-1", "sess-1")

    asyncio.run(repo.list("sess-1", None))
    sql, params = connection.statements[-1]
    assert "session_id = %s" in sql and "user_id IS NULL" in sql
    assert params == ("sess-1",)

    asyncio.run(repo.delete("sess-1", "doc-1", None))
    sql, params = connection.statements[-1]
    assert sql.lstrip().startswith("DELETE")
    assert "user_id IS NULL" in sql
    assert params == ("doc-1", "sess-1")


def test_postgres_owner_queries_keep_parameter_order():
    connection = _FakeConnection()
    repo = _postgres_repo(connection)

    asyncio.run(repo.get("sess-1", "doc-1", "user-1"))
    sql, params = connection.statements[-1]
    assert "user_id = %s" in sql
    assert params == ("doc-1", "sess-1", "user-1")

    asyncio.run(repo.list("sess-1", "user-1"))
    sql, params = connection.statements[-1]
    assert "session_id = %s" in sql and "user_id = %s" in sql
    assert params == ("sess-1", "user-1")

    asyncio.run(repo.delete("sess-1", "doc-1", "user-1"))
    sql, params = connection.statements[-1]
    assert sql.lstrip().startswith("DELETE")
    assert params == ("doc-1", "sess-1", "user-1")

    asyncio.run(repo.list_for_user("user-1"))
    sql, params = connection.statements[-1]
    assert "user_id = %s" in sql
    assert params == ("user-1",)

    asyncio.run(repo.get_for_user("user-1", "doc-1"))
    sql, params = connection.statements[-1]
    assert "id = %s" in sql and "user_id = %s" in sql
    assert params == ("doc-1", "user-1")

    asyncio.run(repo.count_for_user("user-1"))
    sql, params = connection.statements[-1]
    assert "count(*)" in sql.lower() and "user_id = %s" in sql
    assert params == ("user-1",)


# -------------------------------------------------------------- Batch 3: PG lifecycle updates
def test_postgres_update_status_owner_scoped_sql_and_params():
    from datetime import datetime, timezone

    connection = _FakeConnection()
    repo = _postgres_repo(connection)
    asyncio.run(
        repo.update_status(
            "sess-1",
            "doc-1",
            "user-1",
            status="failed",
            error_code="PROCESSING_INTERRUPTED",
            error="Processing was interrupted.",
            page_count=2,
            chunk_count=7,
            updated_at="2026-12-10T01:02:03+00:00",
        )
    )
    sql, params = connection.statements[-1]
    assert sql.startswith("UPDATE documents SET status = %s, error_code = %s, error = %s")
    assert "page_count = COALESCE(%s, page_count)" in sql
    assert "chunk_count = COALESCE(%s, chunk_count)" in sql
    assert "session_id = %s AND user_id = %s" in sql
    assert params == (
        "failed",
        "PROCESSING_INTERRUPTED",
        "Processing was interrupted.",
        2,
        7,
        datetime(2026, 12, 10, 1, 2, 3, tzinfo=timezone.utc),
        "doc-1",
        "sess-1",
        "user-1",
    )


def test_postgres_update_status_without_counts_keeps_existing_and_anonymous_is_null():
    connection = _FakeConnection()
    repo = _postgres_repo(connection)
    asyncio.run(
        repo.update_status(
            "sess-1",
            "doc-1",
            None,
            status="ready",
            updated_at="2026-12-10T01:02:03+00:00",
        )
    )
    sql, params = connection.statements[-1]
    assert "user_id IS NULL" in sql
    # None counts bind as NULL so COALESCE preserves the stored page/chunk counts;
    # error fields bind as NULL (cleared) on a ready transition.
    assert params[1] is None and params[2] is None
    assert params[3] is None and params[4] is None
    assert params[6:] == ("doc-1", "sess-1")


def test_postgres_update_status_missing_record_is_silent_noop_and_errors_propagate():
    # A missing (or foreign-owned) row simply matches no UPDATE: one statement,
    # no exception, None result -- callers cannot distinguish, by design.
    connection = _FakeConnection()
    repo = _postgres_repo(connection)
    result = asyncio.run(
        repo.update_status(
            "sess-1", "missing-doc", "user-1", status="failed",
            updated_at="2026-12-10T01:02:03+00:00",
        )
    )
    assert result is None
    assert len(connection.statements) == 1

    class _ExplodingConnection(_FakeConnection):
        async def execute(self, sql, params=None):
            raise RuntimeError("connection lost")

    exploding = _postgres_repo(_ExplodingConnection())
    with pytest.raises(RuntimeError, match="connection lost"):
        asyncio.run(
            exploding.update_status(
                "sess-1", "doc-1", "user-1", status="failed",
                updated_at="2026-12-10T01:02:03+00:00",
            )
        )


def test_memory_update_status_transitions_and_owner_isolation():
    session_id, document_id = str(uuid.uuid4()), str(uuid.uuid4())
    repo = MemoryDocumentRepository()
    repo.seed(_record(session_id=session_id, document_id=document_id, user_id="user-1"))
    stamp = "2026-12-10T01:02:03+00:00"

    # Wrong owner and wrong session are silent no-ops (consistent with PG scoping).
    asyncio.run(repo.update_status(session_id, document_id, "user-2", status="failed", updated_at=stamp))
    asyncio.run(repo.update_status(str(uuid.uuid4()), document_id, "user-1", status="failed", updated_at=stamp))
    assert asyncio.run(repo.get(session_id, document_id, "user-1")).status == "ready"

    # Missing record: no error, nothing created.
    asyncio.run(repo.update_status(session_id, str(uuid.uuid4()), "user-1", status="failed", updated_at=stamp))
    assert asyncio.run(repo.get(session_id, str(uuid.uuid4()), "user-1")) is None

    # Correct owner transitions status (metadata accepted; memory record is status-only).
    asyncio.run(
        repo.update_status(
            session_id, document_id, "user-1", status="failed",
            error_code="PROCESSING_INTERRUPTED", error="interrupted",
            chunk_count=3, updated_at=stamp,
        )
    )
    assert asyncio.run(repo.get(session_id, document_id, "user-1")).status == "failed"


# -------------------------------------------------------------- Batch 3 G3: ownership isolation
def test_postgres_confirm_row_is_owner_scoped_under_row_lock():
    """Task 13: confirm_row reads exactly one owner/session-scoped row FOR UPDATE;
    anonymous records use IS NULL, authenticated use the bound user parameter."""
    for user_id, clause, params in (
        (None, "user_id IS NULL", ("doc-1", "sess-1")),
        ("user-1", "user_id = %s", ("doc-1", "sess-1", "user-1")),
    ):
        connection = _FakeConnection()
        repo = _postgres_repo(connection)
        result = asyncio.run(
            repo.confirm_row("sess-1", "doc-1", user_id, lock_timeout_seconds=1.0)
        )
        assert result is None  # fake returns no rows: foreign/missing alike
        sql, actual_params = connection.statements[-1]
        assert sql.lstrip().startswith("SELECT")
        assert "FOR UPDATE" in sql
        assert clause in sql
        assert actual_params == params


def _auth_repo(connection):
    from app.auth.repository import PostgresAuthRepository

    repo = PostgresAuthRepository(LOCAL_DSN, LOCAL_DSN, is_production=False)

    async def fake_pool():
        return _FakePool(connection)

    repo._get_pool = fake_pool
    return repo


def test_postgres_auth_session_queries_are_user_scoped():
    """Task 13: auth session listing/revocation SQL can never touch another
    user's sessions -- every statement carries the bound user predicate, and
    revoke-others additionally excludes only the caller's current session."""
    connection = _FakeConnection()
    repo = _auth_repo(connection)

    assert asyncio.run(repo.list_sessions("user-1")) == []
    sql, params = connection.statements[-1]
    assert "WHERE user_id = %s AND revoked_at IS NULL" in sql
    assert params == ("user-1",)

    assert asyncio.run(repo.get_session("sess-1")) is None
    sql, params = connection.statements[-1]
    assert "WHERE id = %s AND revoked_at IS NULL" in sql
    assert params == ("sess-1",)

    removed = asyncio.run(
        repo.revoke_other_sessions("user-1", "sess-keep", "2026-12-10T01:02:03+00:00")
    )
    assert removed == 0  # fake returns no rows
    updates = [stmt for stmt in connection.statements if stmt[0].startswith("UPDATE")]
    assert len(updates) == 2
    assert "WHERE user_id = %s AND session_id <> %s" in updates[0][0]
    assert updates[0][1][1:] == ("user-1", "sess-keep")
    assert "WHERE user_id = %s AND id <> %s" in updates[1][0]
    assert updates[1][1][1:] == ("user-1", "sess-keep")


# -------------------------------------------------------------- Batch 3 G3: recovery after failure
def test_statement_failure_maps_generic_and_next_update_succeeds():
    """Tasks 14/15: a transient statement failure surfaces as the generic 503
    (no driver sentinel text), is not retried within the call, leaves no
    poisoned pool/cache state, and the very next update succeeds."""
    import psycopg

    from app.errors import AppError

    class FlakyConnection(_FakeConnection):
        def __init__(self):
            super().__init__()
            self.fail_updates = True

        async def execute(self, sql, params=None):
            if self.fail_updates and sql.lstrip().upper().startswith("UPDATE"):
                self.statements.append((sql, params))
                raise psycopg.OperationalError("connection lost sentinel-host")
            return await super().execute(sql, params)

    connection = FlakyConnection()
    repo = _postgres_repo(connection)
    stamp = "2026-12-10T01:02:03+00:00"

    with pytest.raises(AppError) as exc:
        asyncio.run(
            repo.update_status("sess-1", "doc-1", "user-1", status="failed", updated_at=stamp)
        )
    assert exc.value.code == "DATABASE_UNAVAILABLE"
    assert "sentinel-host" not in exc.value.message
    assert len(connection.statements) == 1  # executed statement never retried

    connection.fail_updates = False
    asyncio.run(
        repo.update_status("sess-1", "doc-1", "user-1", status="ready", updated_at=stamp)
    )
    sql, params = connection.statements[-1]
    assert sql.startswith("UPDATE documents") and params[0] == "ready"
