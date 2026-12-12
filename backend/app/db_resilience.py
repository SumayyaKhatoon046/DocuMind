"""Bounded database connection recovery and safe error mapping.

Only connection acquisition / pool initialisation is retried: those operations are
idempotent. A SQL statement that may already have executed is never retried, because a
non-idempotent write could be applied twice. Transient connection errors become a generic
``503 DATABASE_UNAVAILABLE`` that never carries the DSN, driver text or SQL.
"""
import asyncio
import logging
from contextlib import asynccontextmanager

from app.errors import AppError

logger = logging.getLogger("documind")

_BACKOFF_BASE_SECONDS = 0.1
_BACKOFF_MAX_SECONDS = 1.0


def database_unavailable() -> AppError:
    return AppError(
        503,
        "DATABASE_UNAVAILABLE",
        "The service is temporarily unavailable. Please try again in a moment.",
    )


def is_transient_db_error(exc: BaseException) -> bool:
    """True only for connection-level failures, never programming or data errors."""
    try:
        import psycopg
        from psycopg_pool import PoolTimeout
    except ImportError:  # pragma: no cover - drivers are required in production
        return False
    return isinstance(exc, (psycopg.OperationalError, PoolTimeout))


def _backoff_delay(attempt: int) -> float:
    return min(_BACKOFF_BASE_SECONDS * (2**attempt), _BACKOFF_MAX_SECONDS)


async def open_pool_with_retries(open_pool, *, attempts: int):
    """Run an idempotent pool-initialisation callable with bounded exponential backoff."""
    attempts = max(1, attempts)
    for attempt in range(attempts):
        try:
            return await open_pool()
        except Exception as exc:
            if not is_transient_db_error(exc):
                raise
            if attempt == attempts - 1:
                logger.warning(
                    "Database pool initialization failed after %d attempts.", attempts
                )
                raise database_unavailable() from None
            await asyncio.sleep(_backoff_delay(attempt))


@asynccontextmanager
async def db_connection(pool, **kwargs):
    """Acquire a pooled connection, mapping connection failures to 503.

    The body is not retried. If it raises a transient connection error, the caller gets
    the generic 503 instead of driver details; the statement's outcome is whatever the
    database decided and the client must not assume it did not run.
    """
    try:
        async with pool.connection(**kwargs) as conn:
            yield conn
    except Exception as exc:
        if is_transient_db_error(exc):
            logger.warning("Database connection failed (details withheld).")
            raise database_unavailable() from None
        raise
