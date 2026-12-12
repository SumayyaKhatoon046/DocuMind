"""Finding 12: validated pool limits and deployment connection-budget arithmetic.

Pure arithmetic only: these tests never open a database connection.
"""
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.database_budget import (
    MIGRATION_CONNECTIONS_PER_RUN,
    RUNTIME_POOLS_PER_PROCESS,
    calculate_connection_budget,
)


# --------------------------------------------------------------------------- settings
def test_pool_limits_have_safe_defaults():
    settings = Settings(_env_file=None)
    assert settings.database_pool_min_size == 1
    assert settings.database_pool_max_size == 5
    assert settings.database_pool_min_size <= settings.database_pool_max_size


@pytest.mark.parametrize(
    "kwargs",
    [
        {"database_pool_min_size": 0},
        {"database_pool_min_size": -1},
        {"database_pool_max_size": 0},
        {"database_pool_max_size": 101},
        {"database_pool_min_size": 6, "database_pool_max_size": 5},
    ],
)
def test_invalid_pool_limits_are_refused(kwargs):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **kwargs)


def test_valid_custom_pool_limits_are_accepted():
    settings = Settings(
        _env_file=None, database_pool_min_size=2, database_pool_max_size=20
    )
    assert settings.database_pool_min_size == 2
    assert settings.database_pool_max_size == 20


# --------------------------------------------------------------------------- budget arithmetic
def test_budget_counts_both_runtime_pools_per_process():
    settings = Settings(_env_file=None, database_pool_max_size=5)

    budget = calculate_connection_budget(settings)

    assert RUNTIME_POOLS_PER_PROCESS == 2
    assert budget.runtime == 2 * 5
    assert budget.migration == MIGRATION_CONNECTIONS_PER_RUN
    assert budget.total == 11


def test_budget_scales_with_workers_and_instances():
    settings = Settings(_env_file=None, database_pool_max_size=4)

    budget = calculate_connection_budget(settings, workers=2, instances=3)

    assert budget.runtime == 2 * 4 * 2 * 3
    assert budget.total == 2 * 4 * 2 * 3 + 1


def test_budget_accounts_for_concurrent_migrations_and_none_running():
    settings = Settings(_env_file=None, database_pool_max_size=5)

    assert calculate_connection_budget(settings, concurrent_migrations=0).total == 10
    assert calculate_connection_budget(settings, concurrent_migrations=3).migration == 3


def test_budget_reflects_the_configured_max_size_not_a_hard_coded_value():
    small = Settings(_env_file=None, database_pool_max_size=2)
    large = Settings(_env_file=None, database_pool_max_size=10)

    assert calculate_connection_budget(small).runtime == 4
    assert calculate_connection_budget(large).runtime == 20


@pytest.mark.parametrize(
    "kwargs",
    [
        {"workers": 0},
        {"instances": 0},
        {"concurrent_migrations": -1},
    ],
)
def test_budget_rejects_invalid_arguments(kwargs):
    settings = Settings(_env_file=None)

    with pytest.raises(ValueError):
        calculate_connection_budget(settings, **kwargs)


def test_documented_default_budget_matches_the_module():
    """DEPLOYMENT.md quotes 2 x 5 x 1 x 1 + 1 = 11 for the committed defaults."""
    settings = Settings(_env_file=None)
    repo_root = Path(__file__).resolve().parents[2]
    deployment = (repo_root / "DEPLOYMENT.md").read_text(encoding="utf-8")

    budget = calculate_connection_budget(settings, workers=1, instances=1)

    assert budget.total == 11
    assert "2 × DATABASE_POOL_MAX_SIZE × W × I" in deployment


def test_render_blueprint_pool_pins_match_settings_defaults():
    """Task 18: the numeric pool/timeout values pinned in render.yaml must equal
    the Settings defaults the budget arithmetic assumes (2 runtime pools x
    pinned max x 1 worker + 1 migration connection = documented ceiling), and
    the single-worker pin the budget relies on must still be present."""
    import re

    repo_root = Path(__file__).resolve().parents[2]
    render = (repo_root / "render.yaml").read_text(encoding="utf-8")
    pins = dict(re.findall(r"key:\s*(DATABASE_[A-Z_]+)\s*\n\s*value:\s*(\S+)", render))
    defaults = Settings(_env_file=None)

    for key, field in (
        ("DATABASE_POOL_MIN_SIZE", "database_pool_min_size"),
        ("DATABASE_POOL_MAX_SIZE", "database_pool_max_size"),
        ("DATABASE_CONNECT_TIMEOUT_SECONDS", "database_connect_timeout_seconds"),
        (
            "DATABASE_MIGRATION_STATEMENT_TIMEOUT_SECONDS",
            "database_migration_statement_timeout_seconds",
        ),
        (
            "DATABASE_ADVISORY_LOCK_TIMEOUT_SECONDS",
            "database_advisory_lock_timeout_seconds",
        ),
    ):
        assert key in pins, key
        assert int(pins[key]) == int(getattr(defaults, field)), key

    assert "--workers 1" in render
    budget = calculate_connection_budget(defaults, workers=1, instances=1)
    assert budget.runtime == 2 * int(pins["DATABASE_POOL_MAX_SIZE"])
    assert budget.total == budget.runtime + MIGRATION_CONNECTIONS_PER_RUN == 11
