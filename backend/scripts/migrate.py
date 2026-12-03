"""One-command PostgreSQL/Neon migration runner.

    python scripts/migrate.py            # show the SQL plan and pending migrations only
    python scripts/migrate.py --apply    # show the plan, then apply pending migrations

Migrations use DATABASE_URL_DIRECT when it is set, otherwise DATABASE_URL.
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
    print_plan,
    read_plan,
    run_migrations,
    validate_database_url,
)


async def main() -> int:
    parser = argparse.ArgumentParser(description="Apply DocuMind database migrations safely")
    parser.add_argument("--apply", action="store_true", help="Apply pending migrations after showing the plan")
    args = parser.parse_args()

    settings = get_settings()
    dsn = (settings.database_url_direct or settings.database_url).strip()
    if not dsn:
        print("DATABASE_URL (or DATABASE_URL_DIRECT) is not set. Nothing was changed.")
        return 2
    try:
        validate_database_url(dsn, allow_local=True)
        plan = read_plan()
    except MigrationError as exc:
        print(f"Migration refused: {exc}")
        return 2

    try:
        import psycopg
    except ImportError:
        print("psycopg is not installed. Run: pip install -r requirements.txt")
        return 2

    try:
        async with await psycopg.AsyncConnection.connect(dsn) as conn:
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
