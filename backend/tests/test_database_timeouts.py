"""Finding 11: explicit connection, pool, migration, and advisory-lock timeouts."""
import asyncio

import psycopg_pool
import pytest
from pydantic import ValidationError

from app.auth.repository import PostgresAuthRepository
from app.config import Settings
from app.migrations import (
    MigrationError,
    migration_lock,
    read_plan,
    run_migrations,
    set_migration_statement_timeout,
)
from app.services.document_repo import PostgresDocumentRepository
from tests.test_migrations_lock import FakeConnection

LOCAL = "postgresql://user:pass@localhost:5432/documind?sslmode=disable"


def _run(coro):
    return asyncio.run(coro)


# --------------------------------------------------------------------------- settings
def test_timeout_settings_have_safe_defaults_and_validation():
    settings = Settings(_env_file=None)
    assert settings.database_connect_timeout_seconds == 10
    assert settings.database_pool_timeout_seconds == 10
    assert settings.database_migration_statement_timeout_seconds == 300
    assert settings.database_advisory_lock_timeout_seconds == 60

    for kwargs in (
        {"database_connect_timeout_seconds": 0},
        {"database_connect_timeout_seconds": 301},
        {"database_pool_timeout_seconds": 0},
        {"database_migration_statement_timeout_seconds": 0},
        {"database_advisory_lock_timeout_seconds": 0},
    ):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **kwargs)


# --------------------------------------------------------------------------- pool timeouts
@pytest.mark.parametrize(
    "module, factory",
    [
        ("app.auth.repository", PostgresAuthRepository),
        ("app.services.document_repo", PostgresDocumentRepository),
    ],
)
def test_runtime_pool_receives_explicit_timeouts_and_limits(
    monkeypatch, module, factory
):
    created = []

    class FakePool:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.opened = 0
            self.closed = 0
            created.append(self)

        async def open(self):
            self.opened += 1

        async def close(self):
            self.closed += 1

    settings = Settings(
        _env_file=None,
        database_connect_timeout_seconds=7,
        database_pool_timeout_seconds=3,
        database_pool_min_size=2,
        database_pool_max_size=9,
    )
    monkeypatch.setattr(psycopg_pool, "AsyncConnectionPool", FakePool)
    monkeypatch.setattr(module + ".get_settings", lambda: settings)

    repo = factory(LOCAL, LOCAL, is_production=False)
    assert _run(repo._get_pool()) is created[0]

    pool = created[0]
    assert pool.kwargs["timeout"] == 3
    assert pool.kwargs["kwargs"] == {"connect_timeout": 7}
    assert pool.kwargs["min_size"] == 2
    assert pool.kwargs["max_size"] == 9
    assert pool.opened == 1 and pool.closed == 0


# --------------------------------------------------------------------------- advisory lock
def test_advisory_lock_timeout_is_bounded_and_safe():
    conn = FakeConnection(lock_available=False)

    async def scenario():
        with pytest.raises(MigrationError, match="Timed out waiting") as excinfo:
            async with migration_lock(conn, timeout_seconds=0):
                pass

        message = str(excinfo.value)
        assert "postgresql://" not in message
        assert "user:pass" not in message
        assert "No migration was applied" in message

    _run(scenario())

    assert not any("pg_advisory_unlock" in sql for sql in conn.sql_calls())
    assert conn.calls[0][0].strip().startswith("SELECT pg_try_advisory_lock")


def test_available_advisory_lock_is_acquired_and_released():
    conn = FakeConnection(lock_available=True)

    async def scenario():
        async with migration_lock(conn, timeout_seconds=1):
            assert any("pg_try_advisory_lock" in sql for sql in conn.sql_calls())

    _run(scenario())

    assert conn.calls[-1][0] == "SELECT pg_advisory_unlock(%s)"


# --------------------------------------------------------------------------- statement timeout
def test_statement_timeout_is_explicit_milliseconds():
    conn = FakeConnection()

    _run(set_migration_statement_timeout(conn, 1.5))

    call = next(
        (sql, params)
        for sql, params in conn.calls
        if "set_config('statement_timeout'" in sql
    )
    assert "SELECT set_config('statement_timeout', %s, false)" in call[0]
    assert call[1] == ("1500ms",)


def test_run_migrations_sets_the_statement_timeout_before_work():
    plan = read_plan()
    conn = FakeConnection(applied={version for version, _ in plan})

    _run(run_migrations(conn, statement_timeout_seconds=2, lock_timeout_seconds=1))

    timeout_calls = [
        params
        for sql, params in conn.calls
        if "set_config('statement_timeout'" in sql
    ]
    assert timeout_calls == [("2000ms",)]
    assert conn.calls[0][0].strip().startswith("SELECT set_config('statement_timeout'")
