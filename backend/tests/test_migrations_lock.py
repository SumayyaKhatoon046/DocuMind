"""Migration advisory-lock tests. No database connection is opened.

The fake connection records SQL calls so the tests can prove that the lock is
acquired before the ledger/check/apply work and released on every exit path.
"""
import asyncio
import logging

import pytest

from app.migrations import (
    MIGRATION_LOCK_KEY,
    migration_lock,
    read_plan,
    run_migrations,
)

LOCK_SQL = "SELECT pg_advisory_lock(%s)"
UNLOCK_SQL = "SELECT pg_advisory_unlock(%s)"


class _Cursor:
    def __init__(self, rows=()):
        self._rows = list(rows)

    async def fetchall(self):
        return self._rows


class _Transaction:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        self.conn.transactions.append("begin")
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self.conn.transactions.append("rollback" if exc_type else "commit")
        return False


class FakeConnection:
    """Records calls; never talks to PostgreSQL."""

    def __init__(self, applied=(), fail_on=None, fail_unlock=False):
        self.applied = set(applied)
        self.fail_on = fail_on
        self.fail_unlock = fail_unlock
        self.calls = []
        self.transactions = []

    async def execute(self, sql, params=None):
        self.calls.append((sql, params))
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError("simulated migration failure")
        if self.fail_unlock and "pg_advisory_unlock" in sql:
            raise RuntimeError("simulated unlock failure")
        if sql.strip().startswith("SELECT version FROM schema_migrations"):
            return _Cursor((version,) for version in sorted(self.applied))
        return _Cursor()

    def transaction(self):
        return _Transaction(self)

    def sql_calls(self):
        return [sql for sql, _ in self.calls]


class _ConnectionContext:
    """Mimics ``async with await connect(...) as conn`` cleanup."""

    def __init__(self, conn):
        self.conn = conn
        self.closed = False

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, exc_type, exc, tb):
        self.closed = True
        return False


def _run(coro):
    return asyncio.run(coro)


def test_lock_key_is_a_stable_positive_bigint():
    assert MIGRATION_LOCK_KEY == 0x646F63756D696E64
    assert 0 < MIGRATION_LOCK_KEY < 2**63


def test_lock_is_acquired_then_released_on_success():
    conn = FakeConnection()

    async def scenario():
        async with migration_lock(conn):
            assert any("pg_advisory_lock" in sql for sql in conn.sql_calls())

    _run(scenario())
    assert conn.calls[0] == (LOCK_SQL, (MIGRATION_LOCK_KEY,))
    assert conn.calls[-1] == (UNLOCK_SQL, (MIGRATION_LOCK_KEY,))


def test_lock_is_released_when_the_body_raises():
    conn = FakeConnection()

    async def scenario():
        with pytest.raises(RuntimeError, match="boom"):
            async with migration_lock(conn):
                raise RuntimeError("boom")

    _run(scenario())
    assert UNLOCK_SQL in conn.sql_calls()


def test_unlock_failure_does_not_mask_a_successful_body(caplog):
    conn = FakeConnection(fail_unlock=True)

    async def scenario():
        async with migration_lock(conn):
            return "ok"

    with caplog.at_level(logging.WARNING):
        assert _run(scenario()) == "ok"
    assert "not released explicitly" in caplog.text


def test_cancellation_inside_the_lock_releases_and_closes_the_connection():
    conn = FakeConnection()
    context = _ConnectionContext(conn)

    async def scenario():
        entered = asyncio.Event()

        async def body():
            async with context as active:
                async with migration_lock(active):
                    entered.set()
                    await asyncio.sleep(3600)  # cancelled below; not a timing test

        task = asyncio.create_task(body())
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    _run(scenario())

    assert context.closed
    assert conn.calls[-1] == (UNLOCK_SQL, (MIGRATION_LOCK_KEY,))
    assert conn.sql_calls().count(UNLOCK_SQL) == 1


def test_cancellation_is_not_masked_when_unlock_fails(caplog):
    conn = FakeConnection(fail_unlock=True)
    context = _ConnectionContext(conn)

    async def scenario():
        entered = asyncio.Event()

        async def body():
            async with context as active:
                async with migration_lock(active):
                    entered.set()
                    await asyncio.sleep(3600)  # cancelled below; not a timing test

        task = asyncio.create_task(body())
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    with caplog.at_level(logging.WARNING):
        _run(scenario())

    assert context.closed
    assert "not released explicitly" in caplog.text


def test_lock_acquisition_failure_does_not_attempt_unlock():
    conn = FakeConnection(fail_on="pg_advisory_lock")

    async def scenario():
        with pytest.raises(RuntimeError, match="simulated migration failure"):
            async with migration_lock(conn):
                pass

    _run(scenario())
    assert not any("pg_advisory_unlock" in sql for sql in conn.sql_calls())


def test_nested_locks_acquire_and_release_the_same_number_of_times():
    conn = FakeConnection()

    async def scenario():
        async with migration_lock(conn):
            async with migration_lock(conn):
                pass

    _run(scenario())
    acquires = [sql for sql in conn.sql_calls() if "pg_advisory_lock" in sql]
    releases = [sql for sql in conn.sql_calls() if "pg_advisory_unlock" in sql]
    assert len(acquires) == 2
    assert len(releases) == 2


def test_run_migrations_locks_before_reading_applied_versions():
    plan = read_plan()
    conn = FakeConnection(applied={version for version, _ in plan})

    applied_now = _run(run_migrations(conn))

    assert applied_now == []
    assert conn.calls[0] == (LOCK_SQL, (MIGRATION_LOCK_KEY,))
    assert conn.calls[-1] == (UNLOCK_SQL, (MIGRATION_LOCK_KEY,))
    sql_calls = conn.sql_calls()
    assert any("CREATE TABLE IF NOT EXISTS schema_migrations" in sql for sql in sql_calls)
    # The lock is the very first statement, before the ledger/check statements.
    assert sql_calls[0] == LOCK_SQL


def test_run_migrations_applies_in_order_and_records_the_ledger():
    plan = read_plan()
    conn = FakeConnection(applied=set())

    applied_now = _run(run_migrations(conn))

    assert applied_now == [version for version, _ in plan]
    sql_calls = conn.sql_calls()
    for version, sql in plan:
        index = sql_calls.index(sql)
        assert sql_calls[index + 1].startswith("INSERT INTO schema_migrations")
        assert version in sql_calls[index + 1] or version in str(conn.calls[index + 1][1])
    assert len(conn.transactions) == 2 * len(plan)  # begin + commit per migration


def test_run_migrations_releases_the_lock_and_reraises_on_failure():
    conn = FakeConnection(applied=set(), fail_on="CREATE TABLE IF NOT EXISTS users")

    async def scenario():
        with pytest.raises(RuntimeError, match="simulated migration failure"):
            await run_migrations(conn)

    _run(scenario())
    assert conn.calls[-1] == (UNLOCK_SQL, (MIGRATION_LOCK_KEY,))
