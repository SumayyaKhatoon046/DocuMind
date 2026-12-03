"""Versioned, idempotent PostgreSQL migration runner.

Rules enforced here:
  * migrations are plain .sql files, applied in filename order;
  * destructive statements are refused before anything is executed;
  * an applied-version ledger prevents re-running a migration;
  * no connection string, credential or row data is ever printed.
"""
import logging
import re
from pathlib import Path
from urllib.parse import urlsplit

from app.config import is_placeholder_database_url

logger = logging.getLogger("documind")

MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations"
_DESTRUCTIVE = re.compile(
    r"\b(DROP\s+(?:TABLE|INDEX|SCHEMA|COLUMN)|TRUNCATE|DELETE\s+FROM|ALTER\s+TABLE\s+\S+\s+DROP)\b",
    re.IGNORECASE,
)


class MigrationError(Exception):
    """A migration cannot be applied safely."""


def validate_database_url(dsn: str, *, allow_local: bool) -> None:
    """Neon/remote URLs must explicitly require TLS. The value is never echoed."""
    if is_placeholder_database_url(dsn):
        raise MigrationError("DATABASE_URL is missing or still a placeholder.")
    parts = urlsplit(dsn)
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


async def run_migrations(conn, *, echo: bool = False) -> list[str]:
    """Apply all pending migrations. Safe to call on every application start."""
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
