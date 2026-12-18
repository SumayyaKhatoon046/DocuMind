"""M-01: every remote PostgreSQL connection is effectively verify-full.

All tests are offline. No connection is opened: pools are fakes and the migration
script wiring is checked from source. DSNs and credentials must never leak.
"""
import asyncio
import sys
from pathlib import Path

import certifi
import psycopg_pool
import pytest

from app.auth.repository import PostgresAuthRepository
from app.migrations import MigrationError, database_tls_kwargs
from app.services.document_repo import PostgresDocumentRepository

ROOT = Path(__file__).resolve().parents[1]
POOLED = "postgresql://user:pass@ep-example-pooler.us-east-2.aws.neon.tech/documind"
DIRECT = "postgresql://user:pass@ep-example.us-east-2.aws.neon.tech/documind"


def _force_platform(monkeypatch, platform):
    monkeypatch.setattr(sys, "platform", platform)


def _fake_pool(monkeypatch):
    created = []

    class FakePool:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.opened = 0
            self.closed = 0
            created.append(self)

        async def open(self):
            self.opened += 1

        async def close(self):
            self.closed += 1

    monkeypatch.setattr(psycopg_pool, "AsyncConnectionPool", FakePool)
    return created


# --------------------------------------------------------------------------- kwargs
def test_remote_require_is_upgraded_to_verify_full(monkeypatch):
    _force_platform(monkeypatch, "linux")
    kwargs = database_tls_kwargs(f"{POOLED}?sslmode=require", is_production=True)
    assert kwargs == {"sslmode": "verify-full", "sslrootcert": certifi.where()}


def test_explicit_verify_full_is_kept(monkeypatch):
    _force_platform(monkeypatch, "linux")
    kwargs = database_tls_kwargs(f"{POOLED}?sslmode=verify-full", is_production=True)
    assert kwargs == {"sslmode": "verify-full", "sslrootcert": certifi.where()}


def test_explicit_sslrootcert_is_preserved():
    kwargs = database_tls_kwargs(
        f"{POOLED}?sslmode=require&sslrootcert=%2Fetc%2Fssl%2Fca.pem",
        is_production=True,
    )
    assert kwargs == {"sslmode": "verify-full", "sslrootcert": "/etc/ssl/ca.pem"}


def test_windows_remote_uses_certifi_bundle(monkeypatch):
    _force_platform(monkeypatch, "win32")
    kwargs = database_tls_kwargs(f"{POOLED}?sslmode=require", is_production=True)
    assert kwargs == {"sslmode": "verify-full", "sslrootcert": certifi.where()}
    assert Path(certifi.where()).is_file()


def test_windows_explicit_sslrootcert_is_preserved(monkeypatch):
    _force_platform(monkeypatch, "win32")
    kwargs = database_tls_kwargs(
        f"{POOLED}?sslmode=require&sslrootcert=%2Fca.pem", is_production=True
    )
    assert kwargs == {"sslmode": "verify-full", "sslrootcert": "/ca.pem"}


def test_windows_missing_certifi_falls_back_to_system(monkeypatch):
    _force_platform(monkeypatch, "win32")
    monkeypatch.setitem(sys.modules, "certifi", None)
    kwargs = database_tls_kwargs(f"{POOLED}?sslmode=require", is_production=True)
    assert kwargs == {"sslmode": "verify-full", "sslrootcert": "system"}


def test_linux_missing_certifi_falls_back_to_system(monkeypatch):
    _force_platform(monkeypatch, "linux")
    monkeypatch.setitem(sys.modules, "certifi", None)
    kwargs = database_tls_kwargs(f"{POOLED}?sslmode=require", is_production=True)
    assert kwargs == {"sslmode": "verify-full", "sslrootcert": "system"}


def test_linux_explicit_sslrootcert_is_preserved(monkeypatch):
    _force_platform(monkeypatch, "linux")
    kwargs = database_tls_kwargs(
        f"{POOLED}?sslmode=require&sslrootcert=%2Fca.pem", is_production=True
    )
    assert kwargs == {"sslmode": "verify-full", "sslrootcert": "/ca.pem"}


def test_windows_loopback_keeps_no_tls(monkeypatch):
    _force_platform(monkeypatch, "win32")
    assert (
        database_tls_kwargs(
            "postgresql://user:pass@localhost:5432/documind?sslmode=disable",
            is_production=False,
        )
        == {}
    )


def test_runtime_pool_kwargs_windows_uses_certifi(monkeypatch):
    _force_platform(monkeypatch, "win32")
    created = _fake_pool(monkeypatch)
    repo = PostgresAuthRepository(
        f"{POOLED}?sslmode=require", f"{DIRECT}?sslmode=require", is_production=True
    )

    asyncio.run(repo._get_pool())

    assert created[0].kwargs["kwargs"]["sslrootcert"] == certifi.where()


def test_local_development_keeps_no_tls():
    assert (
        database_tls_kwargs(
            "postgresql://user:pass@localhost:5432/documind?sslmode=disable",
            is_production=False,
        )
        == {}
    )


def test_missing_sslmode_is_refused_without_echoing_the_dsn():
    with pytest.raises(MigrationError) as excinfo:
        database_tls_kwargs(POOLED, is_production=True)
    message = str(excinfo.value)
    assert "sslmode=require" in message
    for marker in ("user:pass", "pass@", "documind", "ep-example-pooler"):
        assert marker not in message


# --------------------------------------------------------------------------- pools
@pytest.mark.parametrize(
    "repository",
    [PostgresAuthRepository, PostgresDocumentRepository],
)
def test_runtime_pool_kwargs_force_verify_full(monkeypatch, repository):
    _force_platform(monkeypatch, "linux")
    created = _fake_pool(monkeypatch)
    repo = repository(
        f"{POOLED}?sslmode=require", f"{DIRECT}?sslmode=require", is_production=True
    )

    asyncio.run(repo._get_pool())

    kwargs = created[0].kwargs["kwargs"]
    assert created[0].kwargs["conninfo"] == f"{POOLED}?sslmode=require"
    assert kwargs["sslmode"] == "verify-full"
    assert kwargs["sslrootcert"] == certifi.where()
    assert isinstance(kwargs["connect_timeout"], int)


def test_runtime_pool_keeps_an_explicit_ca(monkeypatch):
    created = _fake_pool(monkeypatch)
    repo = PostgresAuthRepository(
        f"{POOLED}?sslmode=require&sslrootcert=%2Fca.pem",
        f"{DIRECT}?sslmode=require",
        is_production=True,
    )

    asyncio.run(repo._get_pool())

    assert created[0].kwargs["kwargs"]["sslrootcert"] == "/ca.pem"


def test_remote_sslmode_disable_and_duplicate_sslmode_are_refused_without_echoing_dsn():
    """Batch 3 G2 (Task 8): an explicit remote `sslmode=disable` and duplicate
    `sslmode` parameters (conflicting or repeated) are refused, and the error
    never echoes the DSN or its credentials."""
    for dsn in (
        f"{POOLED}?sslmode=disable",
        f"{POOLED}?sslmode=require&sslmode=verify-full",
        f"{POOLED}?sslmode=require&sslmode=require",
    ):
        with pytest.raises(MigrationError) as excinfo:
            database_tls_kwargs(dsn, is_production=True)
        message = str(excinfo.value)
        assert "user:pass" not in message
        assert "ep-example-pooler" not in message
        assert dsn not in message


def test_tls_kwargs_ignore_unrelated_dsn_params_and_refuse_loopback_in_production(monkeypatch):
    """Batch 3 G2 (Task 8): unrelated DSN params (e.g. Neon channel_binding)
    do not disturb the effective verify-full upgrade, and loopback without a
    supported sslmode is refused in production instead of silently downgrading."""
    _force_platform(monkeypatch, "linux")
    kwargs = database_tls_kwargs(
        f"{POOLED}?sslmode=require&channel_binding=require", is_production=True
    )
    assert kwargs == {"sslmode": "verify-full", "sslrootcert": certifi.where()}

    with pytest.raises(MigrationError):
        database_tls_kwargs(
            "postgresql://user:pass@localhost:5432/documind?sslmode=disable",
            is_production=True,
        )


# --------------------------------------------------------------------------- migration script
def test_migration_script_uses_the_same_tls_policy():
    source = (ROOT / "scripts" / "migrate.py").read_text(encoding="utf-8")
    assert "database_tls_kwargs(dsn" in source
    assert "AsyncConnection.connect(" in source
    main_block = source[source.index('if __name__ == "__main__":') :]
    assert "_select_windows_event_loop()" in main_block
    assert main_block.index("_select_windows_event_loop()") < main_block.index(
        "asyncio.run(main())"
    )
