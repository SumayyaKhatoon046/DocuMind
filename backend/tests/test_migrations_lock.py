"""Migration advisory-lock tests. No database connection is opened.

The fake connection records SQL calls so the tests can prove that the lock is
acquired before the ledger/check/apply work and released on every exit path.
"""
import asyncio
import importlib.util
import logging
import sys
from pathlib import Path

import psycopg
import pytest

from app.config import Settings
from app.migrations import (
    MIGRATION_LOCK_KEY,
    migration_lock,
    read_applied_versions,
    read_plan,
    run_migrations,
)

LOCK_SQL = "SELECT pg_try_advisory_lock(%s)"
UNLOCK_SQL = "SELECT pg_advisory_unlock(%s)"


class _Cursor:
    def __init__(self, rows=()):
        self._rows = list(rows)

    async def fetchall(self):
        return self._rows

    async def fetchone(self):
        return self._rows[0] if self._rows else None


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

    def __init__(
        self,
        applied=(),
        fail_on=None,
        fail_unlock=False,
        ledger_exists=True,
        checksums=None,
        has_checksum_column=True,
        lock_available=True,
    ):
        self.applied = set(applied)
        self.fail_on = fail_on
        self.fail_unlock = fail_unlock
        self.ledger_exists = ledger_exists
        self.has_checksum_column = has_checksum_column
        self.lock_available = lock_available
        self.checksums = (
            dict(checksums)
            if checksums is not None
            else {version: None for version in self.applied}
        )
        self.calls = []
        self.transactions = []
        self.closed = False

    async def execute(self, sql, params=None):
        self.calls.append((sql, params))
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError("simulated migration failure")
        if self.fail_unlock and "pg_advisory_unlock" in sql:
            raise RuntimeError("simulated unlock failure")
        if "pg_attribute" in sql:
            return _Cursor(
                [(1,)] if self.ledger_exists and self.has_checksum_column else []
            )
        if "to_regclass('schema_migrations')" in sql:
            return _Cursor([(self.ledger_exists,)])
        if sql.strip().startswith("SELECT pg_try_advisory_lock"):
            return _Cursor([(self.lock_available,)])
        if sql.strip().startswith("SELECT pg_advisory_unlock"):
            return _Cursor([(True,)])
        if sql.strip().startswith("CREATE TABLE IF NOT EXISTS schema_migrations"):
            # A real IF NOT EXISTS is a no-op on an existing legacy ledger.
            if not self.ledger_exists:
                self.ledger_exists = True
                self.has_checksum_column = True
            return _Cursor()
        if sql.strip().startswith("SELECT version, checksum FROM schema_migrations"):
            return _Cursor(
                (version, self.checksums.get(version))
                for version in sorted(self.applied)
            )
        if sql.strip().startswith("SELECT version FROM schema_migrations"):
            return _Cursor((version,) for version in sorted(self.applied))
        if sql.strip().startswith("INSERT INTO schema_migrations"):
            if "checksum" in sql:
                version, checksum = params
                self.checksums[version] = checksum
            else:
                version = params[0]
                self.checksums.setdefault(version, None)
            self.applied.add(version)
            return _Cursor()
        return _Cursor()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self.closed = True
        return False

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
            assert any("pg_try_advisory_lock" in sql for sql in conn.sql_calls())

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
    conn = FakeConnection(fail_on="pg_try_advisory_lock")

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
    acquires = [sql for sql in conn.sql_calls() if "pg_try_advisory_lock" in sql]
    releases = [sql for sql in conn.sql_calls() if "pg_advisory_unlock" in sql]
    assert len(acquires) == 2
    assert len(releases) == 2


def test_run_migrations_locks_before_reading_applied_versions():
    plan = read_plan()
    conn = FakeConnection(applied={version for version, _ in plan})

    applied_now = _run(run_migrations(conn))

    assert applied_now == []
    assert conn.calls[-1] == (UNLOCK_SQL, (MIGRATION_LOCK_KEY,))
    sql_calls = conn.sql_calls()
    assert any("CREATE TABLE IF NOT EXISTS schema_migrations" in sql for sql in sql_calls)
    # The statement timeout is configured before the bounded lock attempt, and the
    # lock is acquired before any ledger read.
    assert any("set_config('statement_timeout'" in sql for sql in sql_calls)
    lock_index = sql_calls.index(LOCK_SQL)
    ledger_index = next(
        index
        for index, sql in enumerate(sql_calls)
        if "SELECT version, checksum FROM schema_migrations" in sql
    )
    assert lock_index < ledger_index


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


def _assert_no_write_statements(conn):
    joined = " ".join(conn.sql_calls()).upper()
    for forbidden in ("CREATE", "ALTER", "INSERT", "UPDATE", "DELETE"):
        assert forbidden not in joined


def test_read_applied_versions_missing_ledger_is_empty_and_read_only():
    conn = FakeConnection(ledger_exists=False)

    assert _run(read_applied_versions(conn)) == set()
    assert len(conn.sql_calls()) == 1
    assert "to_regclass('schema_migrations')" in conn.sql_calls()[0]
    _assert_no_write_statements(conn)


def test_read_applied_versions_existing_ledger_reads_versions_without_writes():
    conn = FakeConnection(applied={"001_auth"}, ledger_exists=True)

    assert _run(read_applied_versions(conn)) == {"001_auth"}
    assert any(
        sql.strip().startswith("SELECT version, checksum FROM schema_migrations")
        for sql in conn.sql_calls()
    )
    _assert_no_write_statements(conn)


def test_apply_path_still_creates_missing_ledger():
    conn = FakeConnection(applied=set(), ledger_exists=False)

    applied_now = _run(run_migrations(conn))

    assert applied_now == [version for version, _ in read_plan()]
    assert any(
        "CREATE TABLE IF NOT EXISTS schema_migrations" in sql
        for sql in conn.sql_calls()
    )


def _load_migrate_script():
    path = Path(__file__).resolve().parents[1] / "scripts" / "migrate.py"
    spec = importlib.util.spec_from_file_location("documind_migrate_status_script", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_status_cli_does_not_create_or_alter_a_missing_ledger(
    monkeypatch, capsys
):
    module = _load_migrate_script()
    conn = FakeConnection(applied=set(), ledger_exists=False)

    async def fake_connect(dsn, **kwargs):
        assert kwargs.get("connect_timeout") == 10
        return conn

    settings = Settings(
        _env_file=None,
        app_env="production",
        database_url_direct=(
            "postgresql://user:pass@localhost:5432/documind?sslmode=require"
        ),
    )
    monkeypatch.setattr(module, "get_settings", lambda: settings)
    monkeypatch.setattr(
        psycopg.AsyncConnection, "connect", staticmethod(fake_connect)
    )
    monkeypatch.setattr(sys, "argv", ["migrate.py"])

    assert _run(module.main()) == 0

    output = capsys.readouterr()
    assert "DRY RUN" in output.out
    assert "PENDING" in output.out
    assert conn.closed is True
    assert any("to_regclass('schema_migrations')" in sql for sql in conn.sql_calls())
    _assert_no_write_statements(conn)


# --------------------------------------------------------------------------- Batch 3 G2: atomicity
def _write_plan(tmp_path, files):
    directory = tmp_path / "migrations"
    directory.mkdir(parents=True, exist_ok=True)
    for name, sql in files.items():
        (directory / name).write_text(sql, encoding="utf-8")
    return directory


def test_second_migration_failure_rolls_back_and_keeps_first_applied(tmp_path, monkeypatch):
    """Task 6: each migration runs in its own transaction. When the second
    migration's SQL fails, the first stays applied+recorded, the failed one is
    NOT recorded as applied, its transaction rolls back, and the lock releases."""
    directory = _write_plan(
        tmp_path,
        {
            "001_auth.sql": "CREATE TABLE IF NOT EXISTS aaa_table (id TEXT);\n",
            "002_documents.sql": "CREATE TABLE IF NOT EXISTS bbb_table (id TEXT);\n",
        },
    )
    monkeypatch.setattr("app.migrations.MIGRATIONS_DIR", directory)
    conn = FakeConnection(applied=set(), fail_on="bbb_table", ledger_exists=False)

    with pytest.raises(RuntimeError, match="simulated migration failure"):
        _run(run_migrations(conn, statement_timeout_seconds=1, lock_timeout_seconds=0))

    assert conn.applied == {"001_auth"}
    assert "002_documents" not in conn.checksums
    assert conn.transactions == ["begin", "commit", "begin", "rollback"]
    assert conn.calls[-1] == (UNLOCK_SQL, (MIGRATION_LOCK_KEY,))


def test_ledger_insert_failure_rolls_back_the_migration(tmp_path, monkeypatch):
    """Task 6: if recording the ledger row fails, the migration's transaction
    rolls back and nothing is recorded as applied."""
    directory = _write_plan(
        tmp_path, {"001_auth.sql": "CREATE TABLE IF NOT EXISTS aaa_table (id TEXT);\n"}
    )
    monkeypatch.setattr("app.migrations.MIGRATIONS_DIR", directory)
    conn = FakeConnection(
        applied=set(), fail_on="INSERT INTO schema_migrations", ledger_exists=False
    )

    with pytest.raises(RuntimeError, match="simulated migration failure"):
        _run(run_migrations(conn, statement_timeout_seconds=1, lock_timeout_seconds=0))

    assert conn.applied == set()
    assert conn.transactions == ["begin", "rollback"]
    assert conn.calls[-1] == (UNLOCK_SQL, (MIGRATION_LOCK_KEY,))


def test_previously_applied_migration_is_not_reexecuted(tmp_path, monkeypatch):
    """Task 6: an already-applied migration (checksum-verified) is skipped --
    its SQL never executes again; only the pending one applies."""
    from app.migrations import migration_checksum

    sql_one = "CREATE TABLE IF NOT EXISTS aaa_table (id TEXT);\n"
    directory = _write_plan(
        tmp_path,
        {
            "001_auth.sql": sql_one,
            "002_documents.sql": "CREATE TABLE IF NOT EXISTS bbb_table (id TEXT);\n",
        },
    )
    monkeypatch.setattr("app.migrations.MIGRATIONS_DIR", directory)
    conn = FakeConnection(
        applied={"001_auth"},
        checksums={"001_auth": migration_checksum(sql_one)},
        ledger_exists=True,
        has_checksum_column=True,
    )

    applied = _run(run_migrations(conn, statement_timeout_seconds=1, lock_timeout_seconds=0))

    assert applied == ["002_documents"]
    assert "aaa_table" not in " ".join(conn.sql_calls())
    assert conn.transactions == ["begin", "commit"]


# --------------------------------------------------------------------------- Batch 3 G2: status mode
def _status_settings():
    return Settings(
        _env_file=None,
        app_env="production",
        database_url_direct=(
            "postgresql://user:pass@localhost:5432/documind?sslmode=require"
        ),
    )


def test_migration_status_cli_reports_applied_and_pending_without_writes(monkeypatch, capsys):
    """Task 7: status mode reports applied vs pending versions from the ledger
    and performs no writes of any kind."""
    from app.migrations import migration_checksum

    module = _load_migrate_script()
    plan = read_plan()
    conn = FakeConnection(
        applied={"001_auth"},
        checksums={"001_auth": migration_checksum(plan[0][1])},
        ledger_exists=True,
        has_checksum_column=True,
    )

    async def fake_connect(dsn, **kwargs):
        return conn

    monkeypatch.setattr(module, "get_settings", lambda: _status_settings())
    monkeypatch.setattr(psycopg.AsyncConnection, "connect", staticmethod(fake_connect))
    monkeypatch.setattr(sys, "argv", ["migrate.py"])

    assert _run(module.main()) == 0
    output = capsys.readouterr().out
    assert "001_auth.sql [already applied]" in output
    assert "002_documents.sql [PENDING]" in output
    assert "003_mfa.sql [PENDING]" in output
    assert "user:pass" not in output
    _assert_no_write_statements(conn)


def test_migration_status_cli_refuses_checksum_mismatch_without_writes(monkeypatch, capsys):
    """Task 7: a checksum mismatch is reported (versions only) and refused in
    status mode too -- before any plan is printed as pending/applied."""
    module = _load_migrate_script()
    conn = FakeConnection(
        applied={"001_auth"},
        checksums={"001_auth": "0" * 64},
        ledger_exists=True,
        has_checksum_column=True,
    )

    async def fake_connect(dsn, **kwargs):
        return conn

    monkeypatch.setattr(module, "get_settings", lambda: _status_settings())
    monkeypatch.setattr(psycopg.AsyncConnection, "connect", staticmethod(fake_connect))
    monkeypatch.setattr(sys, "argv", ["migrate.py"])

    assert _run(module.main()) == 2
    output = capsys.readouterr().out
    assert "Migration refused" in output
    assert "001_auth" in output
    assert "user:pass" not in output
    _assert_no_write_statements(conn)


def test_migration_status_cli_refuses_unsafe_plan_before_connecting(tmp_path, monkeypatch, capsys):
    """Task 7: an unsafe migration file is refused during plan validation,
    before any database connection is attempted."""
    module = _load_migrate_script()
    directory = _write_plan(tmp_path, {"001_auth.sql": "DROP TABLE secret_data;\n"})
    monkeypatch.setattr("app.migrations.MIGRATIONS_DIR", directory)
    connect_calls = []

    async def fake_connect(dsn, **kwargs):
        connect_calls.append(dsn)
        raise AssertionError("must not connect")

    monkeypatch.setattr(module, "get_settings", lambda: _status_settings())
    monkeypatch.setattr(psycopg.AsyncConnection, "connect", staticmethod(fake_connect))
    monkeypatch.setattr(sys, "argv", ["migrate.py"])

    assert _run(module.main()) == 2
    output = capsys.readouterr().out
    assert connect_calls == []
    assert "Migration refused" in output
    assert "DROP TABLE" not in output
    assert "secret_data" not in output
    assert "user:pass" not in output


# --------------------------------------------------------------------------- Batch 3 G3: contention
def test_second_runner_cannot_apply_while_first_holds_the_lock():
    """Task 12: while runner 1 holds the advisory lock, runner 2 (even with a
    zero timeout) is refused before executing any migration SQL or recording
    anything; once runner 1 releases, runner 2 can acquire the lock."""
    from app.migrations import MigrationError

    conn1 = FakeConnection(applied=set())
    conn2 = FakeConnection(applied=set(), lock_available=False)

    async def scenario():
        async with migration_lock(conn1, timeout_seconds=0):
            with pytest.raises(MigrationError, match="Timed out"):
                await run_migrations(
                    conn2, statement_timeout_seconds=1, lock_timeout_seconds=0
                )
            # Nothing was applied or recorded by the refused second runner:
            # its only calls are the statement-timeout config and lock polls.
            calls2 = conn2.sql_calls()
            assert conn2.applied == set()
            assert not any("CREATE TABLE IF NOT EXISTS users" in sql for sql in calls2)
            assert not any(sql.startswith("INSERT INTO schema_migrations") for sql in calls2)
        conn2.lock_available = True
        async with migration_lock(conn2, timeout_seconds=0):
            pass

    _run(scenario())
    assert conn1.calls[-1] == (UNLOCK_SQL, (MIGRATION_LOCK_KEY,))
    assert conn2.calls[-1] == (UNLOCK_SQL, (MIGRATION_LOCK_KEY,))


def test_lock_acquisition_connection_failure_propagates_without_unlock():
    """Task 12: a connection failure while acquiring the lock propagates, no
    unlock is attempted (nothing was acquired), and the body never runs."""

    class LockDownConnection(FakeConnection):
        async def execute(self, sql, params=None):
            if "pg_try_advisory_lock" in sql:
                self.calls.append((sql, params))
                raise RuntimeError("connection refused sentinel")
            return await super().execute(sql, params)

    conn = LockDownConnection(applied=set())
    body_ran = []

    async def scenario():
        with pytest.raises(RuntimeError, match="connection refused sentinel"):
            async with migration_lock(conn, timeout_seconds=0):
                body_ran.append(True)

    _run(scenario())
    assert body_ran == []
    assert any("pg_try_advisory_lock" in sql for sql in conn.sql_calls())
    assert not any("pg_advisory_unlock" in sql for sql in conn.sql_calls())


# --------------------------------------------------------------------------- Batch 3 G4: CLI safety
def test_migration_cli_apply_success_exit_zero_and_ledger_created(monkeypatch, capsys):
    """Task 17: --apply is the only executing mode; on success it exits 0,
    reports the applied count, creates the ledger, records every migration,
    and prints no connection details."""
    module = _load_migrate_script()
    conn = FakeConnection(applied=set(), ledger_exists=False)

    async def fake_connect(dsn, **kwargs):
        return conn

    monkeypatch.setattr(module, "get_settings", lambda: _status_settings())
    monkeypatch.setattr(psycopg.AsyncConnection, "connect", staticmethod(fake_connect))
    monkeypatch.setattr(sys, "argv", ["migrate.py", "--apply"])

    assert _run(module.main()) == 0
    output = capsys.readouterr().out
    assert "Applied 4 migration(s)" in output
    assert "001_auth" in output and "003_mfa" in output
    assert "user:pass" not in output
    assert conn.applied == {"001_auth", "002_documents", "003_mfa", "004_mfa_recovery_codes"}
    assert conn.ledger_exists is True
    assert conn.closed is True


def test_migration_cli_apply_failure_exit_one_generic_output(monkeypatch, capsys):
    """Task 17: a failure during apply exits 1 with the generic withheld-details
    message -- no driver text, no DSN -- and records nothing as applied."""
    module = _load_migrate_script()
    conn = FakeConnection(
        applied=set(),
        ledger_exists=True,
        has_checksum_column=True,
        checksums={},
        fail_on="CREATE TABLE IF NOT EXISTS users",
    )

    async def fake_connect(dsn, **kwargs):
        return conn

    monkeypatch.setattr(module, "get_settings", lambda: _status_settings())
    monkeypatch.setattr(psycopg.AsyncConnection, "connect", staticmethod(fake_connect))
    monkeypatch.setattr(sys, "argv", ["migrate.py", "--apply"])

    assert _run(module.main()) == 1
    output = capsys.readouterr().out
    assert "withheld" in output
    assert "simulated migration failure" not in output
    assert "user:pass" not in output
    assert conn.applied == set()


def test_migration_cli_empty_plan_refused_before_connecting(tmp_path, monkeypatch, capsys):
    """Task 17: an empty migration plan is refused (exit 2) during plan
    validation -- before any database connection is attempted."""
    module = _load_migrate_script()
    empty = tmp_path / "empty-migrations"
    empty.mkdir()
    monkeypatch.setattr("app.migrations.MIGRATIONS_DIR", empty)
    connect_calls = []

    async def fake_connect(dsn, **kwargs):
        connect_calls.append(dsn)
        raise AssertionError("must not connect")

    monkeypatch.setattr(module, "get_settings", lambda: _status_settings())
    monkeypatch.setattr(psycopg.AsyncConnection, "connect", staticmethod(fake_connect))
    monkeypatch.setattr(sys, "argv", ["migrate.py", "--apply"])

    assert _run(module.main()) == 2
    output = capsys.readouterr().out
    assert connect_calls == []
    assert "Migration refused" in output
    assert "user:pass" not in output
