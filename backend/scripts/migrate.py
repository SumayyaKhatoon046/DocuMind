"""One-command PostgreSQL/Neon migration runner.

    python scripts/migrate.py            # show the SQL plan and pending migrations only
    python scripts/migrate.py --apply    # show the plan, then apply pending migrations

Migrations use only DATABASE_URL_DIRECT (the direct, non-pooler Neon URL). A missing,
blank, pooled or invalid URL is refused before any connection is attempted.
Credentials are never printed. Remote Neon/PostgreSQL URLs must include
sslmode=require or sslmode=verify-full; every remote connection is upgraded to
full certificate and hostname verification before it is opened.

Without --apply, the command is a read-only status check: it takes the
advisory lock, then only checks whether schema_migrations exists and reads
its version rows. It never creates or alters the ledger. With --apply, the
command creates the ledger when necessary and applies pending migrations.
"""
import argparse
import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import get_settings  # noqa: E402
from app.migrations import (  # noqa: E402
    MigrationError,
    database_tls_kwargs,
    migration_lock,
    plan_checksums,
    print_plan,
    read_ledger,
    read_plan,
    resolve_migration_dsn,
    run_migrations,
    set_migration_statement_timeout,
    verify_applied_checksums,
)


def _select_windows_event_loop() -> bool:
    """psycopg async connect needs add_reader; the Windows Proactor loop lacks it."""
    if sys.platform != "win32" or not hasattr(asyncio, "WindowsSelectorEventLoopPolicy"):
        return False
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    return True


async def main() -> int:
    parser = argparse.ArgumentParser(description="Apply DocuMind database migrations safely")
    parser.add_argument("--apply", action="store_true", help="Apply pending migrations after showing the plan")
    args = parser.parse_args()

    settings = get_settings()
    try:
        # Validate before any connection: DATABASE_URL_DIRECT must exist, be a direct
        # (non-pooler) Neon URL, and use TLS. There is no pooled fallback.
        dsn = resolve_migration_dsn(settings)
        plan = read_plan()
    except MigrationError as exc:
        print(f"Migration refused: {exc}")
        return 2

    try:
        import psycopg
    except ImportError:
        print("psycopg is not installed. Run: pip install -r requirements.txt -c constraints.txt")
        return 2

    try:
        async with await psycopg.AsyncConnection.connect(
            dsn,
            connect_timeout=settings.database_connect_timeout_seconds,
            # Identical effective TLS policy as the runtime pools: overrides the DSN's
            # sslmode=require with verify-full and adds a system CA when none is supplied.
            **database_tls_kwargs(dsn, is_production=settings.is_production),
        ) as conn:
            # Bound status/ledger queries too; the apply path sets the same value.
            await set_migration_statement_timeout(
                conn, settings.database_migration_statement_timeout_seconds
            )
            # Hold the advisory lock across the plan/apply decision so two deploys
            # cannot check and then apply migrations at the same time. Status
            # uses the read-only ledger reader; only run_migrations (via
            # --apply below) may create the ledger.
            async with migration_lock(
                conn,
                timeout_seconds=settings.database_advisory_lock_timeout_seconds,
            ):
                ledger = await read_ledger(conn)
                verify_applied_checksums(ledger, plan_checksums(plan))
                done = ledger.versions
                if ledger.versions and not ledger.has_checksum_column:
                    print(
                        "WARNING: schema_migrations has no checksum column, so the "
                        "contents of applied migrations cannot be verified. Existing "
                        "rows were not modified. See DEPLOYMENT.md for the separately "
                        "approved checksum baseline procedure."
                    )
                print_plan(plan, done)
                pending = sorted({version for version, _ in plan} - done)
                if not pending:
                    print("\nAll migrations are already applied. Nothing was changed.")
                    return 0
                if not args.apply:
                    print(f"\nDRY RUN: {len(pending)} migration(s) pending. Re-run with --apply to execute.")
                    return 0
                applied = await run_migrations(
                    conn,
                    statement_timeout_seconds=(
                        settings.database_migration_statement_timeout_seconds
                    ),
                    lock_timeout_seconds=(
                        settings.database_advisory_lock_timeout_seconds
                    ),
                )
                print(f"\nApplied {len(applied)} migration(s): {', '.join(applied)}")
                return 0
    except MigrationError as exc:
        print(f"Migration refused: {exc}")
        return 2
    except Exception:
        # Never echo the exception: driver errors can contain connection details.
        print("Database connection or migration failed. The connection string was withheld.")
        return 1


if __name__ == "__main__":
    _select_windows_event_loop()
    raise SystemExit(asyncio.run(main()))
