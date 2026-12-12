"""D6: bounded DB recovery, safe error mapping and no retry of executed statements."""
import asyncio

import psycopg
import pytest
from pydantic import ValidationError

from app import db_resilience
from app.config import Settings
from app.errors import AppError
from app.services.document_repo import PostgresDocumentRepository


def _run(coro):
    return asyncio.run(coro)


def test_database_pool_settings_have_safe_defaults_and_validation():
    settings = Settings(_env_file=None)
    assert settings.database_pool_timeout_seconds == 10
    assert settings.database_connect_max_attempts == 3
    with pytest.raises(ValidationError):
        Settings(_env_file=None, database_pool_timeout_seconds=0)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, database_connect_max_attempts=0)


def test_pool_initialisation_retries_transient_failures_then_succeeds(monkeypatch):
    monkeypatch.setattr(db_resilience, "_backoff_delay", lambda attempt: 0)
    calls = []

    async def open_pool():
        calls.append(1)
        if len(calls) < 3:
            raise psycopg.OperationalError("connection refused")
        return "pool"

    assert _run(db_resilience.open_pool_with_retries(open_pool, attempts=3)) == "pool"
    assert len(calls) == 3


def test_pool_initialisation_permanent_failure_is_generic_503(monkeypatch):
    monkeypatch.setattr(db_resilience, "_backoff_delay", lambda attempt: 0)
    calls = []

    async def open_pool():
        calls.append(1)
        raise psycopg.OperationalError("host=secret.example password=hunter2")

    with pytest.raises(AppError) as exc:
        _run(db_resilience.open_pool_with_retries(open_pool, attempts=3))

    assert exc.value.status_code == 503
    assert exc.value.code == "DATABASE_UNAVAILABLE"
    assert "secret.example" not in exc.value.message
    assert "hunter2" not in exc.value.message
    assert len(calls) == 3


def test_pool_initialisation_does_not_retry_programming_errors(monkeypatch):
    monkeypatch.setattr(db_resilience, "_backoff_delay", lambda attempt: 0)
    calls = []

    async def open_pool():
        calls.append(1)
        raise ValueError("a bug, not an outage")

    with pytest.raises(ValueError):
        _run(db_resilience.open_pool_with_retries(open_pool, attempts=3))
    assert len(calls) == 1


def test_connection_acquisition_timeout_maps_to_503():
    class TimedOutPool:
        def connection(self, **kwargs):
            raise psycopg.OperationalError("could not connect: secret dsn")

    async def use():
        async with db_resilience.db_connection(TimedOutPool()):
            pass

    with pytest.raises(AppError) as exc:
        _run(use())
    assert exc.value.status_code == 503
    assert exc.value.code == "DATABASE_UNAVAILABLE"
    assert "secret dsn" not in exc.value.message


def test_executed_statement_is_never_retried():
    class FailingConnection:
        def __init__(self):
            self.calls = 0

        async def execute(self, *args, **kwargs):
            self.calls += 1
            raise psycopg.OperationalError("connection lost mid-query")

    connection = FailingConnection()

    class Pool:
        def connection(self, **kwargs):
            class Manager:
                async def __aenter__(self):
                    return connection

                async def __aexit__(self, *args):
                    return False

            return Manager()

    async def write():
        async with db_resilience.db_connection(Pool()) as conn:
            await conn.execute("DELETE FROM documents WHERE id = %s", ("x",))

    with pytest.raises(AppError) as exc:
        _run(write())
    assert exc.value.code == "DATABASE_UNAVAILABLE"
    assert connection.calls == 1, "a statement that may have run must never be retried"


def test_partially_initialised_pool_is_closed_after_final_failure(monkeypatch):
    import psycopg_pool

    monkeypatch.setattr(db_resilience, "_backoff_delay", lambda attempt: 0)
    created = []

    class FakePool:
        def __init__(self, **kwargs):
            self.closed = 0
            created.append(self)

        async def open(self):
            raise psycopg.OperationalError("pool endpoint unavailable")

        async def close(self):
            self.closed += 1

    monkeypatch.setattr(psycopg_pool, "AsyncConnectionPool", FakePool)

    repo = PostgresDocumentRepository(
        "postgresql://user:pass@localhost:5432/documind?sslmode=disable",
        "postgresql://user:pass@localhost:5432/documind?sslmode=disable",
    )
    with pytest.raises(AppError) as exc:
        _run(repo._get_pool())

    assert exc.value.code == "DATABASE_UNAVAILABLE"
    assert len(created) == 3
    assert all(pool.closed == 1 for pool in created)
    assert repo._pool is None


# --------------------------------------------------------------------------- Batch 3 G3: classification
def _pool_returning(connection):
    class Pool:
        def connection(self, **kwargs):
            class Manager:
                async def __aenter__(self):
                    return connection

                async def __aexit__(self, *args):
                    return False

            return Manager()

    return Pool()


def test_integrity_violation_is_never_retried_or_misclassified():
    """Task 14: a data-integrity error (unique violation) is not transient, so
    db_connection must neither retry the executed statement nor map it to the
    503 outage error -- it propagates once, untouched, for upper layers to map."""

    class ViolatingConnection:
        def __init__(self):
            self.calls = 0

        async def execute(self, *args, **kwargs):
            self.calls += 1
            raise psycopg.errors.UniqueViolation("duplicate key sentinel-value")

    connection = ViolatingConnection()

    async def write():
        async with db_resilience.db_connection(_pool_returning(connection)) as conn:
            await conn.execute("INSERT INTO documents (id) VALUES (%s)", ("doc-1",))

    with pytest.raises(psycopg.errors.UniqueViolation):
        _run(write())
    assert connection.calls == 1


def test_statement_operational_error_is_generic_and_never_echoes_sentinels():
    """Task 14 (sentinel variant of the never-retry rule): a mid-statement
    operational failure maps to the generic 503 with no host/credential text
    from the driver message, and the statement ran exactly once."""

    class DownConnection:
        def __init__(self):
            self.calls = 0

        async def execute(self, *args, **kwargs):
            self.calls += 1
            raise psycopg.OperationalError("host=secret.example password=hunter2")

    connection = DownConnection()

    async def write():
        async with db_resilience.db_connection(_pool_returning(connection)) as conn:
            await conn.execute("UPDATE documents SET status = %s", ("failed",))

    with pytest.raises(AppError) as exc:
        _run(write())
    assert exc.value.code == "DATABASE_UNAVAILABLE"
    assert "secret.example" not in exc.value.message
    assert "hunter2" not in exc.value.message
    assert connection.calls == 1


# --------------------------------------------------------------------------- Batch 3 G3: recovery
def test_repository_recovers_on_next_acquisition_after_persistent_failure(monkeypatch):
    """Task 15: a persistent pool-init outage fails closed (503, no cached
    half-open pool, every failed pool closed); once the fake endpoint heals,
    the very next acquisition succeeds and ping works -- no restart needed."""
    import psycopg_pool

    monkeypatch.setattr(db_resilience, "_backoff_delay", lambda attempt: 0)
    settings = Settings(_env_file=None, database_connect_max_attempts=2)
    monkeypatch.setattr(
        "app.services.document_repo.get_settings", lambda: settings
    )
    state = {"fail": True}
    created = []

    class _Conn:
        async def execute(self, *args, **kwargs):
            return None

    class FakePool:
        def __init__(self, **kwargs):
            self.opened = 0
            self.closed = 0
            created.append(self)

        async def open(self):
            if state["fail"]:
                raise psycopg.OperationalError("endpoint down")
            self.opened += 1

        async def close(self):
            self.closed += 1

        def connection(self, **kwargs):
            class Manager:
                async def __aenter__(self):
                    return _Conn()

                async def __aexit__(self, *args):
                    return False

            return Manager()

    monkeypatch.setattr(psycopg_pool, "AsyncConnectionPool", FakePool)
    repo = PostgresDocumentRepository(
        "postgresql://user:pass@localhost:5432/documind?sslmode=disable",
        "postgresql://user:pass@localhost:5432/documind?sslmode=disable",
        is_production=False,
    )

    with pytest.raises(AppError) as exc:
        _run(repo._get_pool())
    assert exc.value.code == "DATABASE_UNAVAILABLE"
    assert repo._pool is None
    assert len(created) == 2  # bounded attempts
    assert all(pool.closed == 1 for pool in created)

    state["fail"] = False
    pool = _run(repo._get_pool())
    assert pool.opened == 1
    _run(repo.ping())  # safe subsequent request against the recovered pool
    _run(repo.close())
    assert pool.closed == 1
    assert repo._pool is None


@pytest.mark.parametrize(
    "module_name, factory",
    [
        ("app.auth.repository", "PostgresAuthRepository"),
        ("app.services.document_repo", "PostgresDocumentRepository"),
    ],
)
def test_repository_close_releases_pool_once_and_reopens_on_demand(monkeypatch, module_name, factory):
    """Batch 3 G2 (Task 9): close() before first use is a no-op that constructs
    nothing; after a successful init it closes the pool exactly once (repeated
    close is a no-op), clears the cached pool, and the next acquisition builds
    a fresh pool instead of reusing the closed one."""
    import importlib

    import psycopg_pool

    module = importlib.import_module(module_name)
    factory_cls = getattr(module, factory)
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

    monkeypatch.setattr(psycopg_pool, "AsyncConnectionPool", FakePool)
    settings = Settings(
        _env_file=None,
        database_connect_timeout_seconds=7,
        database_pool_timeout_seconds=3,
        database_pool_min_size=1,
        database_pool_max_size=4,
    )
    monkeypatch.setattr(module, "get_settings", lambda: settings)
    repo = factory_cls(
        "postgresql://user:pass@localhost:5432/documind?sslmode=disable",
        "postgresql://user:pass@localhost:5432/documind?sslmode=disable",
        is_production=False,
    )

    _run(repo.close())  # never initialised: constructs nothing, raises nothing
    assert created == []

    first = _run(repo._get_pool())
    _run(repo.close())
    assert first.closed == 1
    assert repo._pool is None
    _run(repo.close())  # idempotent
    assert first.closed == 1

    second = _run(repo._get_pool())
    assert second is not first
    assert second.opened == 1
    _run(repo.close())
    assert second.closed == 1
