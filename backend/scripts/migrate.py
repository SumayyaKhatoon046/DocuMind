"""One-command PostgreSQL/Neon migration runner.

    python scripts/migrate.py            # show the SQL plan and pending migrations only
    python scripts/migrate.py --apply    # show the plan, then apply pending migrations

Migrations use only DATABASE_URL_DIRECT (the direct, non-pooler Neon URL). A missing,
blank, pooled or invalid URL is refused before any connection is attempted.
Credentials are never printed. Neon URLs must include sslmode=require.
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
    applied_versions,
    migration_lock,
    print_plan,
    read_plan,
    resolve_migration_dsn,
    run_migrations,
)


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
        async with await psycopg.AsyncConnection.connect(dsn) as conn:
            # Hold the advisory lock across the plan/apply decision so two deploys
            # cannot check and then apply migrations at the same time.
            async with migration_lock(conn):
                done = await applied_versions(conn)
                print_plan(plan, done)
                pending = sorted({version for version, _ in plan} - done)
                if not pending:
                    print("\nAll migrations are already applied. Nothing was changed.")
                    return 0
                if not args.apply:
                    print(f"\nDRY RUN: {len(pending)} migration(s) pending. Re-run with --apply to execute.")
                    return 0
                applied = await run_migrations(conn)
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
    raise SystemExit(asyncio.run(main()))
