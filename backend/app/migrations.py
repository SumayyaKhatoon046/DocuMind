"""Versioned, idempotent PostgreSQL migration runner.

Rules enforced here:
  * migrations are plain .sql files, applied in filename order;
  * destructive statements are refused before anything is executed;
  * an applied-version ledger prevents re-running a migration;
  * a PostgreSQL advisory lock serializes concurrent runners;
  * no connection string, credential or row data is ever printed.
"""
import logging
import re
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from app.config import is_placeholder_database_url

logger = logging.getLogger("documind")

MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations"

# Stable advisory-lock key: ASCII "documind" as a signed 64-bit big-endian integer.
# Every deployer must use the same value, so never change it without coordinating.
MIGRATION_LOCK_KEY = 0x646F63756D696E64
_DESTRUCTIVE = re.compile(
    r"\b(DROP\s+(?:TABLE|INDEX|SCHEMA|COLUMN)|TRUNCATE|DELETE\s+FROM|ALTER\s+TABLE\s+\S+\s+DROP)\b",
    re.IGNORECASE,
)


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


def validate_database_url(dsn: str, *, allow_local: bool) -> None:
    """Neon/remote URLs must explicitly require TLS. The value is never echoed."""
    if is_placeholder_database_url(dsn):
        raise MigrationError("DATABASE_URL is missing or still a placeholder.")
    parts = _parse_database_url(dsn)
    host = (parts.hostname or "").lower()
    local = host in {"localhost", "127.0.0.1", "::1"}
    query = parts.query.lower()
    if local and allow_local:
        return
    if "sslmode=require" not in query:
        raise MigrationError(
            "A remote DATABASE_URL must include sslmode=require (Neon requires TLS). "
            "Use DATABASE_URL_DIRECT for migrations when a pooler URL is used by the app."
        )


_LOCAL_DB_HOSTS = {"localhost", "127.0.0.1", "::1"}


def is_local_database_url(dsn: str) -> bool:
    """True for a local development database host (never a Neon endpoint)."""
    return (_parse_database_url(dsn).hostname or "").lower() in _LOCAL_DB_HOSTS


def is_pooled_database_url(dsn: str) -> bool:
    """True for a Neon transaction-pooled endpoint (hostname contains '-pooler')."""
    return "-pooler" in (_parse_database_url(dsn).hostname or "").lower()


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
    """Return [(version, SQL)] after rejecting destructive statements."""
    plan = []
    for path in migration_files():
        sql = path.read_text(encoding="utf-8")
        if _DESTRUCTIVE.search(sql):
            raise MigrationError(f"Migration {path.name} contains a destructive statement and was refused.")
        plan.append((path.stem, sql))
    return plan


def print_plan(plan: list[tuple[str, str]], pending: set[str] | None = None) -> None:
    """Print the SQL that is about to run. It contains no credentials or user data."""
    for version, sql in plan:
        state = "PENDING" if pending is None or version in pending else "already applied"
        print(f"--- {version}.sql [{state}] ---")
        print(sql.strip())


async def ensure_ledger(conn) -> None:
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        "version TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"
    )


async def applied_versions(conn) -> set[str]:
    await ensure_ledger(conn)
    cur = await conn.execute("SELECT version FROM schema_migrations")
    rows = await cur.fetchall()
    return {row[0] for row in rows}


@asynccontextmanager
async def migration_lock(conn):
    """Serialize migration runners across processes with a session advisory lock.

    A session-level (not transaction-level) lock is used so it spans the whole
    check-and-apply sequence, including the per-migration transactions, without
    changing those transactions. PostgreSQL session advisory locks are re-entrant
    for the same connection: every ``pg_advisory_lock`` must be matched by one
    ``pg_advisory_unlock``, so nested use (for example, the CLI wrapping
    ``run_migrations``) is safe.

    The lock is released explicitly in ``finally``. If the connection is broken,
    the unlock cannot run; PostgreSQL releases the lock when the session ends.
    """
    await conn.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK_KEY,))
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


async def run_migrations(conn, *, echo: bool = False) -> list[str]:
    """Apply all pending migrations. Safe to call on every application start."""
    async with migration_lock(conn):
        plan = read_plan()
        done = await applied_versions(conn)
        if echo:
            print_plan(plan, done)

        applied_now: list[str] = []
        for version, sql in plan:
            if version in done:
                continue
            async with conn.transaction():
                await conn.execute(sql)
                await conn.execute(
                    "INSERT INTO schema_migrations (version) VALUES (%s) ON CONFLICT DO NOTHING",
                    (version,),
                )
            done.add(version)
            applied_now.append(version)
            logger.info("Applied database migration %s", version)
        return applied_now
