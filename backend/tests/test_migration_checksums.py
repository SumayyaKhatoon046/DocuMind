"""Finding 8: migration checksum protection. No database connection is opened."""
import asyncio
from pathlib import Path

import pytest

import app.migrations as migrations
from app.migrations import (
    MigrationError,
    MigrationLedger,
    migration_checksum,
    plan_checksums,
    read_plan,
    run_migrations,
    verify_applied_checksums,
)
from tests.test_migrations_lock import FakeConnection


def _write_migrations(directory: Path, files: dict[str, str]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    for name, sql in files.items():
        (directory / name).write_text(sql, encoding="utf-8")
    return directory


@pytest.fixture
def migration_plan(tmp_path, monkeypatch):
    def _make(files):
        _write_migrations(tmp_path, files)
        monkeypatch.setattr(migrations, "MIGRATIONS_DIR", tmp_path)
        return read_plan()

    return _make


def _run(coro):
    return asyncio.run(coro)


# --------------------------------------------------------------------------- checksum format
def test_checksum_is_sha256_and_line_ending_independent():
    checksum = migration_checksum("CREATE TABLE t (id TEXT);\n")
    assert len(checksum) == 64
    assert int(checksum, 16) >= 0
    assert migration_checksum("a\r\nb\r\n") == migration_checksum("a\nb\n")


def test_plan_checksums_are_stable_across_reads(migration_plan):
    plan = migration_plan({"001_auth.sql": "CREATE TABLE IF NOT EXISTS t (id TEXT);\n"})

    first = plan_checksums(plan)
    second = plan_checksums(plan)

    assert first == second
    assert first["001_auth"] == migration_checksum(plan[0][1])


# --------------------------------------------------------------------------- unchanged / modified
def test_unchanged_applied_migration_passes(migration_plan):
    plan = migration_plan({"001_auth.sql": "CREATE TABLE IF NOT EXISTS t (id TEXT);\n"})
    expected = plan_checksums(plan)

    verify_applied_checksums(
        MigrationLedger({"001_auth": expected["001_auth"]}, True), expected
    )


def test_modified_applied_migration_is_refused(migration_plan):
    plan = migration_plan(
        {"001_auth.sql": "CREATE TABLE IF NOT EXISTS t (id TEXT, extra TEXT);\n"}
    )
    expected = plan_checksums(plan)
    ledger = MigrationLedger(
        {"001_auth": migration_checksum("CREATE TABLE IF NOT EXISTS t (id TEXT);\n")},
        True,
    )

    with pytest.raises(MigrationError, match="001_auth") as excinfo:
        verify_applied_checksums(ledger, expected)

    message = str(excinfo.value)
    assert "changed" in message
    assert "CREATE TABLE" not in message
    assert "postgresql://" not in message


def test_run_migrations_refuses_before_applying_when_an_applied_file_changed(
    migration_plan,
):
    migration_plan(
        {
            "001_auth.sql": "CREATE TABLE IF NOT EXISTS t (id TEXT, changed TEXT);\n",
            "002_documents.sql": "CREATE TABLE IF NOT EXISTS d (id TEXT);\n",
        }
    )
    conn = FakeConnection(
        applied={"001_auth"},
        checksums={"001_auth": "0" * 64},
        has_checksum_column=True,
    )

    with pytest.raises(MigrationError, match="001_auth"):
        _run(run_migrations(conn, statement_timeout_seconds=1, lock_timeout_seconds=0))

    assert not any(
        sql.startswith("INSERT INTO schema_migrations") for sql in conn.sql_calls()
    )
    assert "002_documents" not in conn.applied


# --------------------------------------------------------------------------- new pending
def test_new_pending_migration_is_applied_and_checksum_recorded(migration_plan):
    plan = migration_plan(
        {
            "001_auth.sql": "CREATE TABLE IF NOT EXISTS a (id TEXT);\n",
            "002_documents.sql": "CREATE TABLE IF NOT EXISTS d (id TEXT);\n",
        }
    )
    expected = plan_checksums(plan)
    conn = FakeConnection(
        applied={"001_auth"},
        checksums={"001_auth": expected["001_auth"]},
        has_checksum_column=True,
    )

    applied = _run(
        run_migrations(conn, statement_timeout_seconds=1, lock_timeout_seconds=0)
    )

    assert applied == ["002_documents"]
    assert conn.checksums["002_documents"] == expected["002_documents"]
    assert any(
        sql.startswith("INSERT INTO schema_migrations (version, checksum)")
        for sql in conn.sql_calls()
    )


def test_new_ledger_is_created_with_checksum_support(migration_plan):
    plan = migration_plan(
        {"001_auth.sql": "CREATE TABLE IF NOT EXISTS a (id TEXT);\n"}
    )
    expected = plan_checksums(plan)
    conn = FakeConnection(applied=set(), ledger_exists=False)

    applied = _run(
        run_migrations(conn, statement_timeout_seconds=1, lock_timeout_seconds=0)
    )

    assert applied == ["001_auth"]
    assert conn.ledger_exists and conn.has_checksum_column
    assert conn.checksums["001_auth"] == expected["001_auth"]
    create_sql = next(
        sql for sql in conn.sql_calls() if "CREATE TABLE IF NOT EXISTS schema_migrations" in sql
    )
    assert "checksum TEXT" in create_sql


# --------------------------------------------------------------------------- legacy compatibility
def test_legacy_ledger_is_read_without_checksums():
    conn = FakeConnection(
        applied={"001_auth"}, ledger_exists=True, has_checksum_column=False
    )
    from app.migrations import read_ledger

    ledger = _run(read_ledger(conn))

    assert ledger.has_checksum_column is False
    assert ledger.checksums == {"001_auth": None}


def test_legacy_ledger_is_extended_without_alter_or_backfill(migration_plan):
    plan = migration_plan(
        {
            "001_auth.sql": "CREATE TABLE IF NOT EXISTS a (id TEXT);\n",
            "002_documents.sql": "CREATE TABLE IF NOT EXISTS d (id TEXT);\n",
        }
    )
    assert [version for version, _ in plan] == ["001_auth", "002_documents"]
    conn = FakeConnection(
        applied={"001_auth"}, ledger_exists=True, has_checksum_column=False
    )

    applied = _run(
        run_migrations(conn, statement_timeout_seconds=1, lock_timeout_seconds=0)
    )

    assert applied == ["002_documents"]
    # The pre-existing row has no invented checksum, and the ledger is not rewritten.
    assert conn.checksums["001_auth"] is None
    assert conn.has_checksum_column is False
    writes = " ".join(conn.sql_calls()).upper()
    assert "ALTER TABLE SCHEMA_MIGRATIONS" not in writes
    assert "UPDATE SCHEMA_MIGRATIONS" not in writes
    assert any(
        sql.startswith("INSERT INTO schema_migrations (version) VALUES (%s)")
        for sql in conn.sql_calls()
    )


# --------------------------------------------------------------------------- Batch 3: planner safety
def test_plan_is_sorted_by_filename_regardless_of_creation_order(migration_plan):
    plan = migration_plan(
        {
            "003_mfa.sql": "CREATE TABLE IF NOT EXISTS c (id TEXT);\n",
            "001_auth.sql": "CREATE TABLE IF NOT EXISTS a (id TEXT);\n",
            "002_documents.sql": "CREATE TABLE IF NOT EXISTS b (id TEXT);\n",
            "notes.txt": "not a migration\n",
            "draft.sql": "CREATE TABLE IF NOT EXISTS ignored (id TEXT);\n",
        }
    )
    # Filename order, non-versioned files ignored by the [0-9]*.sql glob.
    assert [version for version, _ in plan] == ["001_auth", "002_documents", "003_mfa"]


def test_missing_migration_files_are_refused_before_any_execution(tmp_path, monkeypatch):
    empty = tmp_path / "empty"
    empty.mkdir()
    (empty / "notes.txt").write_text("no versioned migrations here\n", encoding="utf-8")
    monkeypatch.setattr(migrations, "MIGRATIONS_DIR", empty)

    with pytest.raises(MigrationError, match="No versioned migration files"):
        read_plan()

    conn = FakeConnection(applied=set(), ledger_exists=False)
    with pytest.raises(MigrationError, match="No versioned migration files"):
        _run(run_migrations(conn, statement_timeout_seconds=1, lock_timeout_seconds=0))
    assert conn.applied == set()
    assert not any(
        sql.startswith("INSERT INTO schema_migrations") for sql in conn.sql_calls()
    )


def test_unsafe_plan_is_refused_before_any_migration_executes(tmp_path, monkeypatch):
    directory = _write_migrations(
        tmp_path,
        {
            "001_auth.sql": "CREATE TABLE IF NOT EXISTS a (id TEXT);\n",
            "002_evil.sql": "DROP TABLE secret_data;\n",
        },
    )
    monkeypatch.setattr(migrations, "MIGRATIONS_DIR", directory)
    conn = FakeConnection(applied=set(), ledger_exists=False)

    with pytest.raises(MigrationError) as excinfo:
        _run(run_migrations(conn, statement_timeout_seconds=1, lock_timeout_seconds=0))

    assert "DROP TABLE" not in str(excinfo.value)
    assert "secret_data" not in str(excinfo.value)
    assert conn.applied == set()
    calls = conn.sql_calls()
    assert not any(sql.startswith("INSERT INTO schema_migrations") for sql in calls)
    assert not any("DROP TABLE" in sql for sql in calls)
