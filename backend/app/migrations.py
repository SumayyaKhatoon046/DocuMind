"""Versioned, idempotent PostgreSQL migration runner.

Rules enforced here:
  * migrations are plain .sql files, applied in filename order;
  * every statement is checked against the conservative add-only SQL policy before
    anything is executed (see ``app.sql_safety``);
  * an applied-version ledger prevents re-running a migration;
  * a PostgreSQL advisory lock serializes concurrent runners;
  * no connection string, credential or row data is ever printed.
"""
import asyncio
import hashlib
import ipaddress
import logging
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from app.config import get_settings, is_placeholder_database_url
from app.sql_safety import UnsafeSqlError, assert_migration_safe

logger = logging.getLogger("documind")

MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations"

# Stable advisory-lock key: ASCII "documind" as a signed 64-bit big-endian integer.
# Every deployer must use the same value, so never change it without coordinating.
MIGRATION_LOCK_KEY = 0x646F63756D696E64
# A bounded try-lock loop avoids an infinite wait; this is the pause between attempts.
_LOCK_POLL_INTERVAL_SECONDS = 0.1


class MigrationError(Exception):
    """A migration cannot be applied safely."""


def _parse_database_url(dsn: str):
    """Split a database URL, converting parser errors into a safe MigrationError.

    ``urlsplit`` raises ``ValueError`` for malformed input (for example an unmatched
    bracketed IPv6 host). The raw value is never included in the message.
    """
    try:
        parts = urlsplit(dsn)
        # Accessing .hostname validates bracketed IPv6 hosts as well.
        _ = parts.hostname
        return parts
    except ValueError:
        raise MigrationError(
            "The database URL is malformed and cannot be parsed. "
            "Check the host (for example a bracketed IPv6 address) and any special characters. "
            "The value was not printed."
        ) from None


def _parse_query_params(query: str) -> dict[str, list[str]]:
    """Parse and group URL query parameters without echoing malformed input."""
    try:
        pairs = parse_qsl(
            query,
            keep_blank_values=True,
            strict_parsing=True,
            errors="strict",
        )
    except ValueError:
        raise MigrationError(
            "The database URL query string is malformed and cannot be parsed. "
            "The value was not printed."
        ) from None
    grouped: dict[str, list[str]] = {}
    for key, value in pairs:
        grouped.setdefault(key, []).append(value)
    return grouped


def _validate_required_sslmode(params: dict[str, list[str]]) -> None:
    """Enforce the remote TLS policy: require or verify-full, exactly once.

    ``require`` keeps existing deployment DSNs working, but it only encrypts the
    connection. Callers that open a connection must use ``database_tls_kwargs`` so the
    effective libpq mode is upgraded to ``verify-full`` (certificate + hostname check).
    """
    values = params.get("sslmode")
    if not values:
        raise MigrationError(
            "A remote DATABASE_URL must include sslmode=require or sslmode=verify-full "
            "(Neon requires TLS). Use DATABASE_URL_DIRECT for migrations when a pooler "
            "URL is used by the app."
        )
    if len(values) > 1:
        # Repeating the same value is a duplicate; different values are conflicting.
        # Neither is accepted: the deployment contract is exactly one sslmode value.
        if len({value.lower() for value in values}) > 1:
            raise MigrationError(
                "The database URL query string contains conflicting sslmode parameters. "
                "Set sslmode=require or sslmode=verify-full exactly once. The value was not printed."
            )
        raise MigrationError(
            "The database URL query string contains duplicate sslmode parameters. "
            "Set sslmode=require or sslmode=verify-full exactly once. The value was not printed."
        )
    if values[0].lower() not in {"require", "verify-full"}:
        raise MigrationError(
            "A remote DATABASE_URL must include sslmode=require or sslmode=verify-full "
            "(Neon requires TLS). Use sslmode=disable only for a local development database. "
            "The value was not printed."
        )


def validate_database_url(dsn: str, *, allow_local: bool) -> None:
    """Neon/remote URLs must explicitly require TLS. The value is never echoed."""
    if is_placeholder_database_url(dsn):
        raise MigrationError("DATABASE_URL is missing or still a placeholder.")
    parts = _parse_database_url(dsn)
    params = _parse_query_params(parts.query)
    host = (parts.hostname or "").lower()
    local = host in {"localhost", "127.0.0.1", "::1"}
    if local and allow_local:
        return
    _validate_required_sslmode(params)


_LOCAL_DB_HOSTS = {"localhost", "127.0.0.1", "::1"}


def is_local_database_url(dsn: str) -> bool:
    """True for a local development database host (never a Neon endpoint)."""
    return (_parse_database_url(dsn).hostname or "").lower() in _LOCAL_DB_HOSTS


def is_pooled_database_url(dsn: str) -> bool:
    """True for a Neon transaction-pooled endpoint (hostname contains '-pooler')."""
    return "-pooler" in (_parse_database_url(dsn).hostname or "").lower()


def _is_loopback_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def validate_runtime_database_url(dsn: str, *, is_production: bool) -> None:
    """Validate the application runtime DATABASE_URL without echoing it.

    Production follows the deployment contract in DEPLOYMENT.md: the runtime
    URL is the pooled Neon endpoint, identified by the standard Neon hostname
    marker ``-pooler``, and remote URLs must require TLS. Custom-domain
    aliases cannot be classified reliably from the hostname alone, so
    production fails closed if that established marker is absent.

    Development preserves the existing localhost workflow, including loopback
    databases without TLS.
    """
    if is_placeholder_database_url(dsn):
        raise MigrationError("DATABASE_URL is missing or still a placeholder.")
    parts = _parse_database_url(dsn)
    params = _parse_query_params(parts.query)
    host = (parts.hostname or "").lower()
    if _is_loopback_host(host):
        if is_production:
            raise MigrationError(
                "DATABASE_URL must not point to localhost or a loopback address "
                "in production; use the pooled Neon runtime URL."
            )
        return
    _validate_required_sslmode(params)
    if is_production and not is_pooled_database_url(dsn):
        raise MigrationError(
            "DATABASE_URL must be the pooled Neon runtime URL in production "
            "(hostname contains '-pooler'); DATABASE_URL_DIRECT is reserved for migrations."
        )


def database_tls_kwargs(dsn: str, *, is_production: bool) -> dict[str, str]:
    """Return connection kwargs that force full TLS verification for remote databases.

    ``psycopg.connect(conninfo, **kwargs)`` gives keyword parameters precedence over the
    conninfo string (verified with psycopg.conninfo.make_conninfo on the installed
    psycopg/libpq). We therefore keep the deployment DSN untouched and override only the
    effective TLS mode at connection time:

    * local development without TLS is preserved (returns an empty dict);
    * a remote DSN that says ``sslmode=require`` is upgraded to ``verify-full``;
    * an explicit ``sslrootcert`` is preserved;
    * when no CA file is supplied, libpq's system trust store is used — except
      on Windows, where bundled libpq cannot resolve ``system`` and the certifi
      CA bundle is used explicitly when available (falling back to ``system``).

    The DSN is never logged or included in an error message.
    """
    parts = _parse_database_url(dsn)
    host = (parts.hostname or "").lower()
    if _is_loopback_host(host) and not is_production:
        return {}
    params = _parse_query_params(parts.query)
    _validate_required_sslmode(params)
    kwargs = {"sslmode": "verify-full"}
    roots = params.get("sslrootcert") or []
    explicit_root = roots[-1].strip() if roots else ""
    if explicit_root:
        kwargs["sslrootcert"] = explicit_root
    elif sys.platform == "win32":
        try:
            import certifi
        except ImportError:  # keep the fail-closed system default
            kwargs["sslrootcert"] = "system"
        else:
            kwargs["sslrootcert"] = certifi.where()
    else:
        kwargs["sslrootcert"] = "system"
    return kwargs


def validate_migration_database_url(dsn: str, *, allow_local: bool) -> None:
    """Validate the dedicated migration DSN before any connection is attempted.

    Migrations use a session-level advisory lock, which Neon only guarantees on a
    direct (non-pooler) connection. The value is never echoed.
    """
    if not dsn.strip():
        raise MigrationError(
            "DATABASE_URL_DIRECT is required for migrations. "
            "Use the direct (non-pooler) Neon connection string."
        )
    try:
        validate_database_url(dsn, allow_local=allow_local)
    except MigrationError as exc:
        raise MigrationError(f"DATABASE_URL_DIRECT is invalid: {exc}") from None
    if is_pooled_database_url(dsn):
        raise MigrationError(
            "DATABASE_URL_DIRECT must be the direct (non-pooler) Neon connection string; "
            "a '-pooler' hostname is not allowed for migrations."
        )


def resolve_migration_dsn(settings) -> str:
    """Return the validated direct DSN used for migrations.

    Production always requires DATABASE_URL_DIRECT. Local development may use a
    localhost DATABASE_URL only when no direct URL is configured; a remote or
    pooled URL is never used for migrations.
    """
    direct = (getattr(settings, "database_url_direct", "") or "").strip()
    if direct:
        validate_migration_database_url(direct, allow_local=not settings.is_production)
        return direct
    if not settings.is_production:
        fallback = (getattr(settings, "database_url", "") or "").strip()
        if fallback and is_local_database_url(fallback) and not is_pooled_database_url(fallback):
            validate_database_url(fallback, allow_local=True)
            logger.warning(
                "DATABASE_URL_DIRECT is not set; using the local DATABASE_URL for migrations "
                "(development only). Set DATABASE_URL_DIRECT for a remote database."
            )
            return fallback
    raise MigrationError(
        "DATABASE_URL_DIRECT is required for migrations. "
        "Use the direct (non-pooler) Neon connection string."
    )


def migration_files() -> list[Path]:
    files = sorted(MIGRATIONS_DIR.glob("[0-9]*.sql"))
    if not files:
        raise MigrationError("No versioned migration files were found.")
    seen: set[str] = set()
    for path in files:
        version = path.stem
        if version in seen:
            raise MigrationError("Two migration files have the same version.")
        seen.add(version)
    return files


def read_plan() -> list[tuple[str, str]]:
    """Return [(version, SQL)] after validating every statement against the policy."""
    plan = []
    for path in migration_files():
        sql = path.read_text(encoding="utf-8")
        try:
            assert_migration_safe(sql)
        except UnsafeSqlError as exc:
            raise MigrationError(f"Migration {path.name} was refused: {exc}") from None
        plan.append((path.stem, sql))
    return plan


def migration_checksum(sql: str) -> str:
    """SHA-256 of normalized UTF-8 SQL text.

    ``Path.read_text`` normalizes CRLF/CR to LF, and this function does the same for
    direct callers, so a Windows and a Linux checkout of an unchanged file agree.
    """
    normalized = sql.replace("\r\n", "\n").replace("\r", "\n")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def plan_checksums(plan: list[tuple[str, str]] | None = None) -> dict[str, str]:
    """Return the expected checksum for every migration file in the plan."""
    if plan is None:
        plan = read_plan()
    return {version: migration_checksum(sql) for version, sql in plan}


@dataclass(frozen=True)
class MigrationLedger:
    """Applied migrations and whether the ledger can store checksums.

    ``checksums[version] is None`` means the row predates checksum protection (or was
    recorded by a legacy runner). Such rows are never rewritten automatically.
    """

    checksums: dict[str, str | None]
    has_checksum_column: bool

    @property
    def versions(self) -> set[str]:
        return set(self.checksums)


def print_plan(plan: list[tuple[str, str]], applied: set[str] | None = None) -> None:
    """Print the SQL that is about to run. It contains no credentials or user data."""
    for version, sql in plan:
        state = "already applied" if applied is not None and version in applied else "PENDING"
        print(f"--- {version}.sql [{state}] ---")
        print(sql.strip())


async def ensure_ledger(conn) -> None:
    """Create a new ledger with checksum support.

    This is CREATE ... IF NOT EXISTS: an existing legacy ledger is left untouched,
    including its rows. It is never ALTERed or backfilled here.
    """
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        "version TEXT PRIMARY KEY, checksum TEXT, "
        "applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"
    )


async def ledger_exists(conn) -> bool:
    """Return whether the migration ledger is visible, without creating it."""
    cur = await conn.execute("SELECT to_regclass('schema_migrations') IS NOT NULL")
    row = await cur.fetchone()
    return bool(row and row[0])


async def ledger_has_checksum_column(conn) -> bool:
    """Read-only check for the optional checksum column on an existing ledger.

    ``pg_attribute`` is used instead of ``information_schema.columns`` so the check
    follows the connection's search_path rather than assuming the ``public`` schema.
    """
    cur = await conn.execute(
        "SELECT 1 FROM pg_attribute "
        "WHERE attrelid = to_regclass('schema_migrations') "
        "AND attname = 'checksum' "
        "AND NOT attisdropped "
        "LIMIT 1"
    )
    return (await cur.fetchone()) is not None


async def read_ledger(conn, *, create: bool = False) -> MigrationLedger:
    """Read the ledger without modifying rows.

    ``create=True`` is the apply path: a missing ledger may be created with checksum
    support. An existing legacy ledger is still only read; no ALTER and no UPDATE is
    ever issued, so production migration history is never rewritten automatically.
    """
    if create:
        await ensure_ledger(conn)
    elif not await ledger_exists(conn):
        return MigrationLedger({}, False)

    has_checksum_column = await ledger_has_checksum_column(conn)
    if has_checksum_column:
        cur = await conn.execute("SELECT version, checksum FROM schema_migrations")
        rows = await cur.fetchall()
        return MigrationLedger(
            {
                str(row[0]): (None if row[1] is None else str(row[1]))
                for row in rows
            },
            True,
        )

    cur = await conn.execute("SELECT version FROM schema_migrations")
    rows = await cur.fetchall()
    return MigrationLedger({str(row[0]): None for row in rows}, False)


def verify_applied_checksums(
    ledger: MigrationLedger, expected: dict[str, str]
) -> None:
    """Refuse to continue when an applied file's content has changed.

    Legacy rows without a stored checksum are tolerated and left untouched. The
    message names only migration versions; it never includes SQL or connection data.
    """
    mismatched = sorted(
        version
        for version, stored in ledger.checksums.items()
        if stored is not None and version in expected and stored != expected[version]
    )
    if mismatched:
        raise MigrationError(
            "One or more applied migration files have changed since they were recorded: "
            + ", ".join(mismatched)
            + ". Refusing to run. Restore the original file(s) or add a new forward "
            "migration; the migration ledger was not modified."
        )
    if ledger.versions and (
        not ledger.has_checksum_column
        or any(value is None for value in ledger.checksums.values())
    ):
        logger.warning(
            "The migration ledger has no checksum baseline for one or more applied "
            "migrations. Existing rows were not modified; see DEPLOYMENT.md for the "
            "separately approved baseline procedure."
        )


async def read_applied_versions(conn) -> set[str]:
    """Read applied versions for status checks without modifying the database.

    This is the status-mode path: it must never create or alter the ledger.
    When the ledger is absent, every known migration is therefore pending.
    """
    ledger = await read_ledger(conn)
    return ledger.versions


async def applied_versions(conn) -> set[str]:
    """Return applied versions for the apply path, creating the ledger if needed."""
    ledger = await read_ledger(conn, create=True)
    return ledger.versions


def _statement_timeout_value(seconds: float) -> str:
    """PostgreSQL accepts milliseconds or an interval string; send an explicit unit."""
    return f"{max(1, int(seconds * 1000))}ms"


async def set_migration_statement_timeout(conn, seconds: float) -> None:
    """Bound every following statement on this dedicated migration connection.

    This is session-level ``set_config`` on a connection the migration command owns.
    It does not change any schema object or migration ledger row.
    """
    await conn.execute(
        "SELECT set_config('statement_timeout', %s, false)",
        (_statement_timeout_value(seconds),),
    )


async def _try_advisory_lock(conn) -> bool:
    cur = await conn.execute("SELECT pg_try_advisory_lock(%s)", (MIGRATION_LOCK_KEY,))
    row = await cur.fetchone()
    return bool(row and row[0])


@asynccontextmanager
async def migration_lock(conn, *, timeout_seconds: float | None = None):
    """Serialize migration runners with a *bounded* session advisory lock.

    ``pg_try_advisory_lock`` is polled until ``timeout_seconds`` expires instead of
    blocking forever in ``pg_advisory_lock``. A session-level (not transaction-level)
    lock spans the whole check-and-apply sequence. PostgreSQL session advisory locks
    are re-entrant for the same connection, so nested use (for example, the CLI
    wrapping ``run_migrations``) is safe.

    The lock is released explicitly in ``finally``. If the connection is broken,
    the unlock cannot run; PostgreSQL releases the lock when the session ends.
    """
    if timeout_seconds is None:
        timeout_seconds = get_settings().database_advisory_lock_timeout_seconds
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.0, timeout_seconds)

    while not await _try_advisory_lock(conn):
        if loop.time() >= deadline:
            raise MigrationError(
                "Timed out waiting for the migration advisory lock. "
                "No migration was applied. The connection string was withheld."
            )
        await asyncio.sleep(
            min(
                _LOCK_POLL_INTERVAL_SECONDS,
                max(0.001, deadline - loop.time()),
            )
        )

    try:
        yield
    finally:
        try:
            await conn.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_KEY,))
        except Exception:
            # Do not mask the original failure; closing the connection releases the lock.
            logger.warning(
                "Migration advisory lock was not released explicitly; "
                "PostgreSQL will release it when the connection closes."
            )


async def run_migrations(
    conn,
    *,
    echo: bool = False,
    statement_timeout_seconds: float | None = None,
    lock_timeout_seconds: float | None = None,
) -> list[str]:
    """Apply all pending migrations through the explicit migration command.

    The apply path creates the ledger when necessary. Application startup, pool
    creation, and readiness checks do not call this function. Applied files must
    still match their recorded checksums; a legacy ledger without checksums is read
    and extended, never rewritten or backfilled automatically.
    """
    if statement_timeout_seconds is None:
        statement_timeout_seconds = (
            get_settings().database_migration_statement_timeout_seconds
        )
    await set_migration_statement_timeout(conn, statement_timeout_seconds)

    async with migration_lock(conn, timeout_seconds=lock_timeout_seconds):
        plan = read_plan()
        expected = plan_checksums(plan)
        ledger = await read_ledger(conn, create=True)
        verify_applied_checksums(ledger, expected)
        done = ledger.versions
        if echo:
            print_plan(plan, done)

        applied_now: list[str] = []
        for version, sql in plan:
            if version in done:
                continue
            async with conn.transaction():
                await conn.execute(sql)
                if ledger.has_checksum_column:
                    await conn.execute(
                        "INSERT INTO schema_migrations (version, checksum) "
                        "VALUES (%s, %s) ON CONFLICT DO NOTHING",
                        (version, expected[version]),
                    )
                else:
                    # Legacy ledger: extend it without ALTERing it or inventing a
                    # baseline for rows recorded before checksum protection existed.
                    await conn.execute(
                        "INSERT INTO schema_migrations (version) VALUES (%s) "
                        "ON CONFLICT DO NOTHING",
                        (version,),
                    )
            done.add(version)
            applied_now.append(version)
            logger.info("Applied database migration %s", version)
        return applied_now
