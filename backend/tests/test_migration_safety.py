"""Stage 1: migrations are explicit-only and /ready is read-only schema-aware."""
import asyncio

import psycopg
import psycopg_pool
import pytest

from app.config import Settings
from app.migrations import resolve_migration_dsn
from app.auth.repository import MemoryAuthRepository, PostgresAuthRepository
from app.services.document_repo import MemoryDocumentRepository, PostgresDocumentRepository

LOCAL_DSN = "postgresql://user:pass@localhost:5432/documind?sslmode=disable"
DIRECT_DSN = "postgresql://user:pass@localhost:5432/documind?sslmode=require"


def _fake_pool(monkeypatch):
    created = []

    class FakePool:
        def __init__(self, **kwargs):
            self.opened = 0
            self.closed = 0
            created.append(self)

        async def open(self):
            self.opened += 1

        async def close(self):
            self.closed += 1

    def forbidden_connect(*args, **kwargs):
        raise AssertionError("pool creation must not connect for migrations")

    monkeypatch.setattr(psycopg_pool, "AsyncConnectionPool", FakePool)
    monkeypatch.setattr(psycopg.AsyncConnection, "connect", forbidden_connect)
    return created


# --------------------------------------------------------------------------- pool creation
def test_auth_pool_creation_does_not_run_migrations(monkeypatch):
    created = _fake_pool(monkeypatch)
    repo = PostgresAuthRepository(LOCAL_DSN, DIRECT_DSN)

    pool = asyncio.run(repo._get_pool())

    assert pool is created[0] and pool.opened == 1 and pool.closed == 0


def test_document_pool_creation_does_not_run_migrations(monkeypatch):
    created = _fake_pool(monkeypatch)
    repo = PostgresDocumentRepository(LOCAL_DSN, DIRECT_DSN)

    pool = asyncio.run(repo._get_pool())

    assert pool is created[0] and pool.opened == 1 and pool.closed == 0


# --------------------------------------------------------------------------- /ready
class _Repo:
    def __init__(self, *, schema=True, ping_error=None):
        self.schema = schema
        self.ping_error = ping_error
        self.calls = []

    async def ping(self):
        self.calls.append("ping")
        if self.ping_error:
            raise self.ping_error

    async def check_schema(self):
        self.calls.append("check_schema")
        return self.schema


def _client_with(make_client, auth, documents):
    client = make_client()
    client.app.state.auth_repository = auth
    client.app.state.document_repository = documents
    return client


def test_ready_does_not_invoke_migrations(make_client, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("/ready must never run migrations")

    monkeypatch.setattr("app.migrations.run_migrations", forbidden)
    client = _client_with(make_client, _Repo(), _Repo())

    assert client.get("/ready").status_code == 200


def test_ready_fails_safely_when_required_schema_is_missing(make_client):
    client = _client_with(make_client, _Repo(schema=False), _Repo())

    response = client.get("/ready")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "NOT_READY"
    text = response.text.lower()
    assert "postgres" not in text and "select" not in text and "dsn" not in text


def test_ready_succeeds_when_database_and_schema_are_available(make_client):
    client = _client_with(make_client, _Repo(), _Repo())

    response = client.get("/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


def test_health_is_liveness_only_and_never_touches_the_database(make_client, monkeypatch):
    async def forbidden(self):
        raise AssertionError("/health must not touch the database")

    monkeypatch.setattr(MemoryAuthRepository, "ping", forbidden)
    monkeypatch.setattr(MemoryDocumentRepository, "ping", forbidden)
    client = make_client()

    assert client.get("/health").status_code == 200


# --------------------------------------------------------------------------- explicit command
def test_explicit_migration_command_prefers_the_direct_url():
    settings = Settings(
        _env_file=None,
        app_env="development",
        database_url="postgresql://user:pass@ep-pooler.example/documind?sslmode=require",
        database_url_direct=DIRECT_DSN,
    )

    assert resolve_migration_dsn(settings) == DIRECT_DSN


# --------------------------------------------------------------------------- schema SQL is read-only
class _Cursor:
    def __init__(self, rows):
        self._rows = list(rows)

    async def fetchone(self):
        return self._rows[0] if self._rows else None

    async def fetchall(self):
        return self._rows


class _Conn:
    """Returns the repository's own required schema, so check_schema() succeeds."""

    def __init__(self, repo):
        self.repo = repo
        self.row_factory = None
        self.statements = []

    async def execute(self, sql, params=None):
        self.statements.append(sql)
        if "information_schema.columns" in sql:
            return _Cursor(
                [
                    {"table_name": table, "column_name": column}
                    for table, column in self.repo._REQUIRED_COLUMNS
                ]
            )
        if "FROM pg_indexes" in sql:
            return _Cursor(
                [
                    {
                        "indexname": name,
                        "indexdef": (
                            "CREATE UNIQUE INDEX " if "object_key" in name else "CREATE INDEX "
                        )
                        + name,
                    }
                    for name in self.repo._REQUIRED_INDEXES
                ]
            )
        if "information_schema.table_constraints" in sql:
            return _Cursor(
                [
                    {
                        "table_name": table,
                        "column_name": column,
                        "constraint_type": kind,
                        "referenced_table_name": referenced_table,
                        "referenced_column_name": referenced_column,
                    }
                    for table, column, kind, referenced_table, referenced_column in (
                        self.repo._REQUIRED_CONSTRAINTS
                    )
                ]
            )
        return _Cursor([])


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


def _read_only_schema_check(repo):
    connection = _Conn(repo)

    async def fake_pool():
        return _Pool(connection)

    repo._get_pool = fake_pool
    assert asyncio.run(repo.check_schema()) is True
    assert connection.statements
    for statement in connection.statements:
        sql = statement.strip().upper()
        assert sql.startswith("SELECT")
        for forbidden in ("CREATE", "ALTER", "INSERT", "UPDATE", "DELETE", "DROP"):
            assert forbidden not in sql


def test_auth_schema_check_is_select_only():
    _read_only_schema_check(PostgresAuthRepository(LOCAL_DSN, DIRECT_DSN))


def test_document_schema_check_is_select_only():
    _read_only_schema_check(PostgresDocumentRepository(LOCAL_DSN, DIRECT_DSN))
