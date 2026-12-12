"""Task 8/14: conservative PostgreSQL migration SQL classifier regression tests.

No database is contacted. The lexer/classifier is pure; migration execution is exercised
with the in-memory FakeConnection from the existing migration-lock tests.
"""
import asyncio
import sys

import psycopg
import pytest

import app.migrations as migrations
from app.config import Settings
from app.migrations import MigrationError, read_plan, run_migrations
from app.sql_safety import UnsafeSqlError, assert_migration_safe, split_statements
from tests.test_migrations_lock import FakeConnection, _load_migrate_script

LOCAL_DSN = "postgresql://user:pass@localhost:5432/documind?sslmode=disable"


def _labels(sql: str) -> list[str]:
    return assert_migration_safe(sql)


# --------------------------------------------------------------------------- lexer
def test_single_quote_doubling_hides_semicolons_and_keywords():
    sql = "CREATE TABLE t (note TEXT DEFAULT 'DROP TABLE users; it''s fine');"
    assert _labels(sql) == ["CREATE TABLE"]
    assert len(split_statements(sql)) == 1


def test_escape_string_backslash_quote_is_handled():
    sql = r"CREATE TABLE t (note TEXT DEFAULT E'it\'s; DROP TABLE users;');"
    assert _labels(sql) == ["CREATE TABLE"]
    assert len(split_statements(sql)) == 1


def test_double_quoted_identifier_is_opaque():
    sql = 'CREATE TABLE "drop; table" ("update" TEXT, "DELETE" TEXT);'
    assert _labels(sql) == ["CREATE TABLE"]
    assert len(split_statements(sql)) == 1


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE TABLE t (body TEXT DEFAULT $$DROP TABLE users;$$);",
        "CREATE TABLE t (body TEXT DEFAULT $tag$DROP TABLE users; $other$ ;$tag$);",
    ],
)
def test_dollar_quoted_bodies_are_opaque(sql):
    assert _labels(sql) == ["CREATE TABLE"]
    assert len(split_statements(sql)) == 1


def test_line_and_nested_block_comments_are_ignored():
    sql = """
    -- DROP TABLE users;
    /* outer /* nested ; DROP TABLE x; */ still a comment */
    CREATE TABLE t (id TEXT);
    """
    assert _labels(sql) == ["CREATE TABLE"]
    assert len(split_statements(sql)) == 1


def test_multiple_safe_statements_are_split():
    sql = """
    CREATE TABLE IF NOT EXISTS a (
        id TEXT
    );
    CREATE UNIQUE INDEX IF NOT EXISTS a_idx
        ON a (id);
    """
    assert _labels(sql) == ["CREATE TABLE", "CREATE UNIQUE INDEX"]
    assert len(split_statements(sql)) == 2


def test_keywords_are_case_insensitive():
    assert _labels("cReAtE tAbLe t (id text);") == ["CREATE TABLE"]


def test_leading_trailing_comments_and_empty_statements_are_ignored():
    sql = " -- c\n ; /* x */ ; CREATE TABLE t (id text); ; -- end\n"
    assert _labels(sql) == ["CREATE TABLE"]
    assert len(split_statements(sql)) == 1


# --------------------------------------------------------------------------- unsafe
@pytest.mark.parametrize(
    "sql",
    [
        "DROP TABLE users;",
        "drop table if exists users;",
        "DROP INDEX idx;",
        "DROP SCHEMA public;",
        "TRUNCATE users;",
        "ALTER TABLE users DROP COLUMN email;",
        "DELETE FROM users;",
        "UPDATE users SET email = 'x';",
        "INSERT INTO users VALUES ('x');",
        "DO $$ BEGIN DROP TABLE users; END $$;",
        "BEGIN; CREATE TABLE t (id text); COMMIT;",
        "SET search_path = public;",
        "SELECT 1;",
        "WITH x AS (DELETE FROM users RETURNING *) SELECT * FROM x;",
        "COPY users TO STDOUT;",
        "CREATE FUNCTION f() RETURNS void AS $$ BEGIN DROP TABLE users; END $$ LANGUAGE plpgsql;",
    ],
)
def test_unsafe_or_unapproved_statement_types_are_rejected(sql):
    with pytest.raises(UnsafeSqlError):
        assert_migration_safe(sql)


def test_destructive_statement_after_a_safe_statement_is_rejected():
    with pytest.raises(UnsafeSqlError, match="statement 2"):
        assert_migration_safe("CREATE TABLE t (id text); DROP TABLE users;")


def test_unsafe_statement_after_comments_and_whitespace_is_rejected():
    with pytest.raises(UnsafeSqlError):
        assert_migration_safe("-- harmless\n\n/* c */\nDROP TABLE users;")


def test_any_unsafe_statement_rejects_the_complete_migration():
    sql = (
        "CREATE TABLE a (id text);\n"
        "CREATE INDEX a_idx ON a (id);\n"
        "UPDATE a SET id = 'x';\n"
    )
    with pytest.raises(UnsafeSqlError, match="statement 3"):
        assert_migration_safe(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE TABLE t (x text DEFAULT 'unterminated);",
        'CREATE TABLE "unterminated (id text);',
        "CREATE TABLE t (x text DEFAULT $tag$unterminated);",
        "CREATE TABLE t (x text DEFAULT $$unterminated);",
        "/* unterminated comment\nCREATE TABLE t (id text);",
        r"CREATE TABLE t (x text DEFAULT E'unterminated\');",
    ],
)
def test_malformed_or_unterminated_lexical_constructs_are_rejected(sql):
    with pytest.raises(UnsafeSqlError):
        assert_migration_safe(sql)


def test_unknown_statement_type_is_rejected():
    with pytest.raises(UnsafeSqlError):
        assert_migration_safe("FROBNICATE TABLE users;")


@pytest.mark.parametrize("sql", ["", "   \n\t", "-- only a comment\n", "/* only */"])
def test_empty_or_comment_only_migrations_are_rejected(sql):
    with pytest.raises(UnsafeSqlError):
        assert_migration_safe(sql)


# --------------------------------------------------------------------------- bypass
def test_keywords_inside_comments_do_not_cause_false_rejection():
    assert _labels("-- DROP TABLE users\nCREATE TABLE t (id text);") == ["CREATE TABLE"]


def test_keywords_inside_strings_do_not_cause_false_rejection():
    sql = "CREATE TABLE t (note text DEFAULT 'DROP TABLE users; DELETE FROM users;');"
    assert _labels(sql) == ["CREATE TABLE"]


def test_comments_between_tokens_do_not_bypass_classification():
    assert _labels("CREATE/* c */TABLE/* c */t (id text);") == ["CREATE TABLE"]
    with pytest.raises(UnsafeSqlError):
        assert_migration_safe("/* c */ DROP/* c */TABLE users;")


def test_case_and_multiline_cannot_bypass_rejection():
    with pytest.raises(UnsafeSqlError):
        assert_migration_safe("dRoP\n\tTaBlE\nusers;")


def test_dollar_quoted_do_body_cannot_bypass_do_rejection():
    with pytest.raises(UnsafeSqlError):
        assert_migration_safe("DO $body$ BEGIN DROP TABLE users; END $body$;")


def test_quoted_identifier_named_drop_is_not_a_keyword():
    assert _labels('CREATE TABLE "drop" ("update" text);') == ["CREATE TABLE"]


def test_on_delete_cascade_inside_create_table_is_allowed():
    sql = """
    CREATE TABLE IF NOT EXISTS child (
        id TEXT PRIMARY KEY,
        parent_id TEXT NOT NULL REFERENCES parent(id) ON DELETE CASCADE
    );
    """
    assert _labels(sql) == ["CREATE TABLE"]


def test_approved_index_forms_are_allowed():
    assert _labels("CREATE INDEX IF NOT EXISTS i ON t (c);") == ["CREATE INDEX"]
    assert _labels("CREATE UNIQUE INDEX i ON t (c);") == ["CREATE UNIQUE INDEX"]
    assert (
        _labels("CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS i ON t (c);")
        == ["CREATE UNIQUE INDEX"]
    )


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE TABLE;",
        "CREATE TABLE IF NOT EXISTS;",
        "CREATE INDEX;",
        "CREATE INDEX IF NOT EXISTS;",
        "CREATE UNIQUE INDEX;",
    ],
)
def test_create_without_a_name_is_rejected(sql):
    with pytest.raises(UnsafeSqlError):
        assert_migration_safe(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE SCHEMA x;",
        "CREATE EXTENSION pgcrypto;",
        "CREATE VIEW v AS SELECT 1;",
        "CREATE OR REPLACE VIEW v AS SELECT 1;",
        "CREATE TEMP TABLE t (id text);",
        "CREATE UNLOGGED TABLE t (id text);",
    ],
)
def test_other_create_forms_are_rejected(sql):
    with pytest.raises(UnsafeSqlError):
        assert_migration_safe(sql)


# --------------------------------------------------------------------------- migrations
def test_real_migrations_are_approved_and_labelled():
    plan = read_plan()
    assert [version for version, _ in plan] == ["001_auth", "002_documents", "003_mfa", "004_mfa_recovery_codes"]

    first = assert_migration_safe(dict(plan)["001_auth"])
    second = assert_migration_safe(dict(plan)["002_documents"])
    third = assert_migration_safe(dict(plan)["003_mfa"])
    fourth = assert_migration_safe(dict(plan)["004_mfa_recovery_codes"])
    assert first and second and third and fourth
    assert set(first) <= {"CREATE TABLE", "CREATE INDEX"}
    assert set(second) <= {"CREATE TABLE", "CREATE INDEX", "CREATE UNIQUE INDEX"}
    assert set(third) <= {"CREATE TABLE", "CREATE INDEX"}
    assert set(fourth) <= {"CREATE TABLE", "CREATE INDEX"}


@pytest.fixture
def migration_dir(tmp_path, monkeypatch):
    def _make(files):
        for name, sql in files.items():
            (tmp_path / name).write_text(sql, encoding="utf-8")
        monkeypatch.setattr(migrations, "MIGRATIONS_DIR", tmp_path)
        return tmp_path

    return _make


def test_read_plan_refuses_unsafe_migration_without_echoing_sql(migration_dir):
    migration_dir(
        {
            "001_ok.sql": "CREATE TABLE ok (id text);\n",
            "002_bad.sql": "DROP TABLE secret_table;\n",
        }
    )

    with pytest.raises(MigrationError) as excinfo:
        read_plan()

    message = str(excinfo.value)
    assert "002_bad.sql" in message
    assert "refused" in message
    assert "secret_table" not in message
    assert "DROP" not in message


def test_run_migrations_refuses_before_executing_migration_sql(migration_dir):
    migration_dir({"001_bad.sql": "DROP TABLE secret_table;\n"})
    conn = FakeConnection(applied=set())

    with pytest.raises(MigrationError):
        asyncio.run(
            run_migrations(conn, statement_timeout_seconds=1, lock_timeout_seconds=0)
        )

    joined = " ".join(conn.sql_calls())
    assert "secret_table" not in joined
    assert not any(sql.startswith("INSERT INTO schema_migrations") for sql in conn.sql_calls())
    assert conn.applied == set()
    assert conn.transactions == []


def test_unsafe_later_migration_prevents_earlier_safe_migration(migration_dir):
    migration_dir(
        {
            "001_safe.sql": "CREATE TABLE safe (id text);\n",
            "002_unsafe.sql": "UPDATE safe SET id = 'x';\n",
        }
    )
    conn = FakeConnection(applied=set())

    with pytest.raises(MigrationError):
        asyncio.run(
            run_migrations(conn, statement_timeout_seconds=1, lock_timeout_seconds=0)
        )

    assert "CREATE TABLE safe" not in " ".join(conn.sql_calls())
    assert conn.applied == set()
    assert conn.transactions == []


def test_execution_failure_rolls_back_and_records_nothing(migration_dir):
    migration_dir({"001_ok.sql": "CREATE TABLE ok_table (id text);\n"})
    conn = FakeConnection(applied=set(), fail_on="CREATE TABLE ok_table")

    with pytest.raises(RuntimeError, match="simulated migration failure"):
        asyncio.run(
            run_migrations(conn, statement_timeout_seconds=1, lock_timeout_seconds=0)
        )

    assert conn.transactions == ["begin", "rollback"]
    assert conn.applied == set()
    assert not any(sql.startswith("INSERT INTO schema_migrations") for sql in conn.sql_calls())


def test_migrate_cli_refuses_unsafe_plan_before_connecting(migration_dir, monkeypatch):
    migration_dir({"001_bad.sql": "DROP TABLE secret_table;\n"})
    module = _load_migrate_script()
    settings = Settings(_env_file=None, app_env="development", database_url=LOCAL_DSN)
    monkeypatch.setattr(module, "get_settings", lambda: settings)

    connected = []

    async def forbidden_connect(*args, **kwargs):
        connected.append(True)
        raise AssertionError("the migration CLI must not connect for a refused plan")

    monkeypatch.setattr(psycopg.AsyncConnection, "connect", staticmethod(forbidden_connect))
    monkeypatch.setattr(sys, "argv", ["migrate.py", "--apply"])

    assert asyncio.run(module.main()) == 2
    assert connected == []
