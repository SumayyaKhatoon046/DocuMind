"""Finding 7: /ready verifies the schema the application actually depends on.

All checks are exercised through fakes: no PostgreSQL connection is opened and no
schema is created, altered or repaired. The expected requirements are also compared
with the real SQL migration files so they cannot drift into invented schema.
"""
import asyncio
import re
from pathlib import Path

import pytest

from app.auth.repository import PostgresAuthRepository
from app.services.document_repo import PostgresDocumentRepository

LOCAL = "postgresql://user:pass@localhost:5432/documind?sslmode=disable"
MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"


class _Cursor:
    def __init__(self, rows):
        self._rows = list(rows)

    async def fetchall(self):
        return self._rows

    async def fetchone(self):
        return self._rows[0] if self._rows else None


class _SchemaConnection:
    """Answers the read-only schema queries from an in-memory description."""

    def __init__(self, *, columns, indexes, constraints, fail_on=()):
        self.columns = set(columns)
        self.indexes = dict(indexes)
        self.constraints = set(constraints)
        self.fail_on = tuple(fail_on)
        self.row_factory = None
        self.statements = []

    async def execute(self, sql, params=None):
        self.statements.append(sql)
        for marker in self.fail_on:
            if marker in sql:
                raise RuntimeError("simulated database failure: " + marker)
        if "information_schema.columns" in sql:
            return _Cursor(
                [
                    {"table_name": table, "column_name": column}
                    for table, column in self.columns
                ]
            )
        if "FROM pg_indexes" in sql:
            return _Cursor(
                [
                    {"indexname": name, "indexdef": definition}
                    for name, definition in self.indexes.items()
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
                        self.constraints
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


def _index_definition(name: str) -> str:
    prefix = "CREATE UNIQUE INDEX " if "object_key" in name else "CREATE INDEX "
    return prefix + name


def _schema(repo):
    return {
        "columns": repo._REQUIRED_COLUMNS,
        "indexes": {name: _index_definition(name) for name in repo._REQUIRED_INDEXES},
        "constraints": repo._REQUIRED_CONSTRAINTS,
    }


def _run_check(repo, connection):
    async def fake_pool():
        return _Pool(connection)

    repo._get_pool = fake_pool
    return asyncio.run(repo.check_schema())


AUTH = lambda: PostgresAuthRepository(LOCAL, LOCAL)  # noqa: E731
DOCUMENTS = lambda: PostgresDocumentRepository(LOCAL, LOCAL)  # noqa: E731
REPOSITORIES = [pytest.param(AUTH, id="auth"), pytest.param(DOCUMENTS, id="documents")]


# --------------------------------------------------------------------------- success
@pytest.mark.parametrize("factory", REPOSITORIES)
def test_complete_schema_is_ready(factory):
    repo = factory()

    assert _run_check(repo, _SchemaConnection(**_schema(repo))) is True


@pytest.mark.parametrize("factory", REPOSITORIES)
def test_schema_checks_are_select_only(factory):
    repo = factory()
    connection = _SchemaConnection(**_schema(repo))

    assert _run_check(repo, connection) is True

    assert connection.statements
    for statement in connection.statements:
        sql = statement.strip().upper()
        assert sql.startswith("SELECT")
        for forbidden in ("CREATE", "ALTER", "INSERT", "UPDATE", "DELETE", "DROP"):
            assert forbidden not in sql


# --------------------------------------------------------------------------- missing tables
@pytest.mark.parametrize("factory", REPOSITORIES)
def test_missing_table_is_not_ready(factory):
    repo = factory()
    values = _schema(repo)
    missing_table = sorted({table for table, _ in repo._REQUIRED_COLUMNS})[0]
    values["columns"] = {
        (table, column)
        for table, column in values["columns"]
        if table != missing_table
    }

    assert _run_check(repo, _SchemaConnection(**values)) is False


# --------------------------------------------------------------------------- missing columns
@pytest.mark.parametrize(
    "factory, required_column",
    [
        (AUTH, ("users", "password_hash")),
        (DOCUMENTS, ("documents", "status")),
    ],
)
def test_missing_required_column_is_not_ready(factory, required_column):
    repo = factory()
    values = _schema(repo)
    assert required_column in values["columns"]
    values["columns"] = set(values["columns"]) - {required_column}

    assert _run_check(repo, _SchemaConnection(**values)) is False


# --------------------------------------------------------------------------- missing indexes
@pytest.mark.parametrize("factory", REPOSITORIES)
def test_missing_required_index_is_not_ready(factory):
    repo = factory()
    values = _schema(repo)
    missing_index = sorted(values["indexes"])[0]
    values["indexes"].pop(missing_index)

    assert _run_check(repo, _SchemaConnection(**values)) is False


def test_non_unique_object_key_index_is_not_ready():
    repo = DOCUMENTS()
    values = _schema(repo)
    values["indexes"]["documents_object_key_idx"] = (
        "CREATE INDEX documents_object_key_idx ON documents(object_key)"
    )

    assert _run_check(repo, _SchemaConnection(**values)) is False


# --------------------------------------------------------------------------- missing constraints
@pytest.mark.parametrize("factory", REPOSITORIES)
def test_missing_required_constraint_is_not_ready(factory):
    repo = factory()
    values = _schema(repo)
    missing_constraint = sorted(values["constraints"])[0]
    values["constraints"] = set(values["constraints"]) - {missing_constraint}

    assert _run_check(repo, _SchemaConnection(**values)) is False


# --------------------------------------------------------------------------- query failures
@pytest.mark.parametrize("factory", REPOSITORIES)
@pytest.mark.parametrize(
    "marker",
    [
        "information_schema.columns",
        "FROM pg_indexes",
        "information_schema.table_constraints",
    ],
)
def test_schema_query_failure_propagates_as_a_failure(factory, marker):
    repo = factory()
    connection = _SchemaConnection(**_schema(repo), fail_on=(marker,))

    with pytest.raises(RuntimeError, match="simulated database failure"):
        _run_check(repo, connection)


# --------------------------------------------------------------------------- /ready integration
class _Repo:
    def __init__(self, *, schema=True, schema_error=None, ping_error=None):
        self.schema = schema
        self.schema_error = schema_error
        self.ping_error = ping_error
        self.calls = []

    async def ping(self):
        self.calls.append("ping")
        if self.ping_error:
            raise self.ping_error

    async def check_schema(self):
        self.calls.append("check_schema")
        if self.schema_error:
            raise self.schema_error
        return self.schema


def _client(make_client, auth, documents):
    client = make_client()
    client.app.state.auth_repository = auth
    client.app.state.document_repository = documents
    return client


@pytest.mark.parametrize(
    "auth, documents",
    [
        (
            _Repo(schema_error=RuntimeError("relation users does not exist")),
            _Repo(),
        ),
        (
            _Repo(),
            _Repo(schema_error=RuntimeError("postgresql://user:pass@db/documind")),
        ),
        (_Repo(schema=False), _Repo()),
        (_Repo(), _Repo(schema=False)),
        (_Repo(ping_error=RuntimeError("SELECT 1 failed for user:pass")), _Repo()),
    ],
)
def test_ready_failure_is_generic_and_never_leaks_details(make_client, auth, documents):
    response = _client(make_client, auth, documents).get("/ready")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "NOT_READY"
    text = response.text.lower()
    for leaked in (
        "postgresql",
        "user:pass",
        "select",
        "information_schema",
        "relation",
        "does not exist",
    ):
        assert leaked not in text


def test_ready_checks_schema_after_ping(make_client):
    auth = _Repo()
    documents = _Repo()

    response = _client(make_client, auth, documents).get("/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready"}
    assert auth.calls == ["ping", "check_schema"]
    assert documents.calls == ["ping", "check_schema"]


# --------------------------------------------------------------------------- migration alignment
def _table_blocks(sql: str) -> dict[str, str]:
    return {
        match.group(1): match.group(2)
        for match in re.finditer(
            r"CREATE TABLE IF NOT EXISTS\s+(\w+)\s*\((.*?)\n\);", sql, re.S
        )
    }


def _table_columns(sql: str) -> dict[str, set[str]]:
    columns: dict[str, set[str]] = {}
    for table, body in _table_blocks(sql).items():
        found = set()
        for raw_line in body.splitlines():
            line = raw_line.strip().rstrip(",")
            if not line or line.startswith("--"):
                continue
            token = line.split()[0]
            if token.upper() in {"PRIMARY", "UNIQUE", "FOREIGN", "CONSTRAINT", "CHECK"}:
                continue
            found.add(token.strip('"'))
        columns[table] = found
    return columns


def _all_migration_sql() -> str:
    return "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted(MIGRATIONS.glob("[0-9]*.sql"))
    )


@pytest.mark.parametrize("factory", REPOSITORIES)
def test_required_schema_matches_the_real_migrations(factory):
    repo = factory()
    sql = _all_migration_sql()
    columns = _table_columns(sql)
    blocks = _table_blocks(sql)

    for table, column in repo._REQUIRED_COLUMNS:
        assert table in columns, table
        assert column in columns[table], (table, column)

    for index_name in repo._REQUIRED_INDEXES:
        assert index_name in sql, index_name

    for table, column, kind, referenced_table, referenced_column in (
        repo._REQUIRED_CONSTRAINTS
    ):
        body = blocks[table]
        if kind == "FOREIGN KEY":
            assert re.search(
                rf"REFERENCES\s+{referenced_table}\s*\(\s*{referenced_column}\s*\)",
                body,
            ), (table, column, referenced_table, referenced_column)
        elif kind == "PRIMARY KEY":
            assert re.search(rf"\b{column}\b[^\n]*PRIMARY KEY", body), (table, column)
        elif kind == "UNIQUE":
            assert re.search(rf"\b{column}\b[^\n]*UNIQUE", body), (table, column)


# --------------------------------------------------------------------------- Batch 3: plan completeness
def test_required_migration_files_exist_in_repository():
    """Regression: deleting/renaming any required migration file must fail loudly
    here, not surface later as a readiness/schema surprise against a live DB."""
    for version in ("001_auth", "002_documents", "003_mfa", "004_mfa_recovery_codes"):
        assert (MIGRATIONS / f"{version}.sql").is_file(), version


def test_real_migrations_define_exactly_the_required_tables():
    """The full migration plan must define every table either repository requires
    (users/auth_sessions/refresh_tokens/email_tokens from 001, documents from 002,
    user_mfa from 003, mfa_recovery_codes from 004) -- a missing table migration
    breaks this exact-set check even if required-schema constants were also trimmed."""
    columns = _table_columns(_all_migration_sql())
    assert set(columns) == {
        "users",
        "auth_sessions",
        "refresh_tokens",
        "email_tokens",
        "documents",
        "user_mfa",
        "mfa_recovery_codes",
    }
    for factory in (AUTH, DOCUMENTS):
        repo = factory()
        required_tables = {table for table, _column in repo._REQUIRED_COLUMNS}
        assert required_tables <= set(columns)


def test_real_documents_object_key_index_is_declared_unique():
    """The alignment checks above verify the index NAME exists in the SQL; the
    object-key uniqueness guarantee additionally needs the UNIQUE declaration
    that exists in 002_documents.sql."""
    sql = (MIGRATIONS / "002_documents.sql").read_text(encoding="utf-8")
    assert re.search(
        r"CREATE\s+UNIQUE\s+INDEX\s+IF\s+NOT\s+EXISTS\s+documents_object_key_idx", sql
    )


# --------------------------------------------------------------------------- Batch 3 G3: integrity
def test_real_migrations_declare_cascade_deletes_for_owned_rows():
    """Task 11: account deletion relies on FK cascades (service comment: "The
    database cascade removes sessions, refresh tokens and email tokens"). Every
    ownership FK must declare ON DELETE CASCADE -- 4 in 001 (sessions.user,
    refresh.user, refresh.session, email_tokens.user), 2 in 002 (documents.user,
    documents.session), 1 in 003 (user_mfa.user) -- or orphaned child rows would
    survive user/session deletion and block or corrupt later lifecycle steps."""
    expected = {"001_auth": 4, "002_documents": 2, "003_mfa": 1}
    for version, count in expected.items():
        sql = (MIGRATIONS / f"{version}.sql").read_text(encoding="utf-8")
        assert sql.count("ON DELETE CASCADE") == count, version
        assert sql.count("REFERENCES") == count, version


def test_real_migrations_check_constraints_match_app_enums():
    """Task 11: CHECK domains in the SQL must match the values the application
    actually writes (email-token kinds, document file types and statuses)."""
    sql001 = (MIGRATIONS / "001_auth.sql").read_text(encoding="utf-8")
    assert "CHECK (kind IN ('verify_email', 'password_reset'))" in sql001
    sql002 = (MIGRATIONS / "002_documents.sql").read_text(encoding="utf-8")
    assert "CHECK (file_type IN ('pdf', 'docx'))" in sql002
    assert "CHECK (status IN ('uploaded', 'processing', 'ready', 'failed'))" in sql002


def test_real_migrations_nullable_and_defaulted_lifecycle_columns():
    """Task 11: load-bearing nullability/defaults -- lifecycle error fields and
    verification/enrolment timestamps are nullable, while chunk_count is
    NOT NULL DEFAULT 0 (repository COALESCE read-backs assume it exists)."""
    blocks = _table_blocks(_all_migration_sql())
    documents = blocks["documents"]
    assert re.search(r"\berror_code\s+TEXT\s*,", documents)
    assert re.search(r"\berror\s+TEXT\s*,", documents)
    assert re.search(r"\bpage_count\s+INTEGER\s*,", documents)
    assert re.search(r"\bchunk_count\s+INTEGER\s+NOT\s+NULL\s+DEFAULT\s+0\b", documents)
    assert re.search(r"\bemail_verified_at\s+TIMESTAMPTZ\s*,", blocks["users"])
    mfa = blocks["user_mfa"]
    assert re.search(r"\benabled_at\s+TIMESTAMPTZ\s*,", mfa)
    assert re.search(r"\blast_used_step\s+BIGINT\s*,", mfa)


# --------------------------------------------------------------------------- Batch 3 G4: no implicit migrations
def test_app_startup_and_health_paths_never_call_migration_runner(monkeypatch, make_client):
    """Task 16: neither app startup (lifespan) nor /health + /ready may invoke
    the migration runner -- applying migrations stays an explicit CLI act."""
    import app.api.health as health_module
    import app.main as main_module

    for module in (main_module, health_module):
        source = Path(module.__file__).read_text(encoding="utf-8")
        assert "run_migrations" not in source, module.__name__

    calls = []

    async def _boom(*args, **kwargs):
        calls.append(1)
        raise AssertionError("migration runner invoked from application runtime")

    monkeypatch.setattr("app.migrations.run_migrations", _boom)
    client = make_client()
    with client as entered:
        assert entered.get("/health").status_code == 200
        assert entered.get("/ready").status_code == 200
    assert calls == []


def test_ready_with_missing_mfa_schema_is_503_and_select_only(make_client):
    """Task 16: a pending/unapplied migration (here: no user_mfa table) makes
    readiness fail closed with 503 -- the probe must not apply it or create
    anything: every statement against both fake connections stays SELECT."""
    auth_values = _schema(AUTH())
    auth_values["columns"] = {
        col for col in auth_values["columns"] if col[0] != "user_mfa"
    }
    auth_conn = _SchemaConnection(**auth_values)
    doc_conn = _SchemaConnection(**_schema(DOCUMENTS()))
    auth_repo, doc_repo = AUTH(), DOCUMENTS()

    async def auth_pool():
        return _Pool(auth_conn)

    async def doc_pool():
        return _Pool(doc_conn)

    auth_repo._get_pool = auth_pool
    doc_repo._get_pool = doc_pool
    client = _client(make_client, auth_repo, doc_repo)

    r = client.get("/ready")
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "NOT_READY"
    for conn in (auth_conn, doc_conn):
        assert conn.statements, "expected at least the ping/schema probes"
        for statement in conn.statements:
            assert statement.strip().upper().startswith("SELECT"), statement


def test_health_is_liveness_only_and_ready_failure_leaks_no_sentinel(make_client):
    """Task 13: /health stays 200 while the database is completely down
    (liveness must not require every dependency), while /ready fails closed
    with the generic 503 body -- driver sentinel text never reaches clients."""
    exploding = _Repo(
        schema_error=RuntimeError("connect failed host=SENTINEL-HOST password=SENTINELPASS"),
        ping_error=RuntimeError("connect failed host=SENTINEL-HOST password=SENTINELPASS"),
    )
    client = _client(make_client, exploding, _Repo())

    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"

    r = client.get("/ready")
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "NOT_READY"
    assert "SENTINEL" not in r.text
