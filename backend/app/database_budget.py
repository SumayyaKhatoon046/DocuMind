"""PostgreSQL connection-budget calculation for deployment documentation.

The runtime app owns two independent pools per process (auth and documents). A
migration run is a separate operator command that opens one direct, non-pooled
session. This module is pure arithmetic: it never connects to a database.
"""
from dataclasses import dataclass

RUNTIME_POOLS_PER_PROCESS = 2  # PostgresAuthRepository + PostgresDocumentRepository
MIGRATION_CONNECTIONS_PER_RUN = 1  # one direct session, never a pool


@dataclass(frozen=True)
class ConnectionBudget:
    runtime: int
    migration: int
    total: int


def calculate_connection_budget(
    settings,
    *,
    workers: int = 1,
    instances: int = 1,
    concurrent_migrations: int = 1,
) -> ConnectionBudget:
    """Return the worst-case connection budget for a deployment.

    ``workers`` is the number of server processes per instance (Gunicorn
    ``--workers``); ``instances`` is the number of deployed instances. The
    result must be compared with a *verified* Neon connection limit before the
    pool size or worker count is increased.
    """
    if workers < 1:
        raise ValueError("workers must be at least 1.")
    if instances < 1:
        raise ValueError("instances must be at least 1.")
    if concurrent_migrations < 0:
        raise ValueError("concurrent_migrations must be >= 0.")

    runtime = (
        settings.database_pool_max_size
        * RUNTIME_POOLS_PER_PROCESS
        * workers
        * instances
    )
    migration = MIGRATION_CONNECTIONS_PER_RUN * concurrent_migrations
    return ConnectionBudget(runtime=runtime, migration=migration, total=runtime + migration)
