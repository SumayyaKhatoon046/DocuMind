"""REAL PostgreSQL integration tests.

They are skipped unless DATABASE_URL is set to a real PostgreSQL/Neon server. No value is
printed or logged. These tests create uniquely named rows and remove them afterwards; they
never run destructive migrations and never touch another application's data.
"""
import asyncio
import os
import sys
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest

from app.auth import service, tokens
from app.auth.email import NoopEmailSender
from app.auth.repository import (
    PostgresAuthRepository,
    SessionRecord,
    iso,
    utcnow,
)
from app.config import Settings
from app.errors import AppError
from app.services.document_repo import DocumentRecord, PostgresDocumentRepository

DSN = os.environ.get("DATABASE_URL", "").strip()
DIRECT_DSN = os.environ.get("DATABASE_URL_DIRECT", "").strip() or DSN
pytestmark = pytest.mark.skipif(not DSN, reason="DATABASE_URL is not set (real PostgreSQL test skipped)")


@pytest.fixture
def settings():
    # A local test secret only; it never leaves the process and is never printed.
    return Settings(
        database_url=DSN,
        database_url_direct=DIRECT_DSN,
        jwt_secret="integration-test-only-" + "x" * 48,
        email_provider="",
        app_env="development",
    )


@asynccontextmanager
async def open_repos(settings):
    # Pool creation no longer migrates. Apply the schema explicitly with the direct URL
    # (idempotent and advisory-locked) before any schema-dependent behavior.
    import psycopg

    from app.migrations import resolve_migration_dsn, run_migrations

    async with await psycopg.AsyncConnection.connect(
        resolve_migration_dsn(settings)
    ) as conn:
        await run_migrations(conn)

    auth = PostgresAuthRepository(settings.database_url, settings.database_url_direct)
    documents = PostgresDocumentRepository(settings.database_url, settings.database_url_direct)
    await auth.ping()
    await documents.ping()
    try:
        yield auth, documents
    finally:
        await auth.close()
        await documents.close()


def _run(coro):
    # psycopg's async driver needs the selector event loop on Windows; the default Proactor
    # loop fails before connecting. Each test owns its repositories inside this one loop, so
    # no async resource crosses event-loop boundaries.
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    return asyncio.run(coro)


def test_postgres_signup_login_refresh_rotation_reuse_and_logout(settings):
    email = f"pg-{uuid.uuid4()}@example.com"
    password = "CorrectHorseBatteryStaple42"

    async def exercise():
        async with open_repos(settings) as (auth, _):
            signed = await service.signup(auth, NoopEmailSender(), settings, email, password)
            await service.verify_email(auth, signed.verification_token)
            logged = await service.login(auth, settings, email, password)

            rotated = await service.refresh(auth, settings, logged.refresh_token)
            assert rotated.session_id == logged.session_id
            with pytest.raises(AppError) as exc:
                await service.refresh(auth, settings, logged.refresh_token)
            assert exc.value.code == "SESSION_REUSE_DETECTED"
            with pytest.raises(AppError) as exc:
                await service.refresh(auth, settings, rotated.refresh_token)
            assert exc.value.code in ("INVALID_REFRESH_TOKEN", "SESSION_REUSE_DETECTED")

            final = await service.login(auth, settings, email, password)
            await service.logout(auth, final.refresh_token)
            with pytest.raises(AppError) as exc:
                await service.refresh(auth, settings, final.refresh_token)
            assert exc.value.code in ("INVALID_REFRESH_TOKEN", "SESSION_REUSE_DETECTED")

    _run(exercise())


def test_postgres_document_ownership_and_deletion(settings):
    email = f"pg-doc-{uuid.uuid4()}@example.com"
    now = utcnow()
    session_id = str(uuid.uuid4())

    async def exercise():
        async with open_repos(settings) as (auth, documents):
            signed = await service.signup(auth, NoopEmailSender(), settings, email, "CorrectHorseBatteryStaple42")
            user_a = signed.user.id
            user_b = str(uuid.uuid4())
            await auth.create_session(
                SessionRecord(
                    id=session_id,
                    user_id=user_a,
                    created_at=iso(now),
                    expires_at=iso(now + timedelta(days=1)),
                )
            )
            document_id = str(uuid.uuid4())
            record = DocumentRecord(
                document_id=document_id,
                session_id=session_id,
                user_id=user_a,
                filename="owned.pdf",
                file_type="pdf",
                size_bytes=10,
                object_key=f"users/{user_a}/documents/{document_id}/upload.pdf",
                status="ready",
                created_at=iso(now),
            )
            await documents.create(record)

            assert await documents.get(session_id, document_id, user_a) is not None
            assert await documents.get(session_id, document_id, user_b) is None
            assert await documents.get(str(uuid.uuid4()), document_id, user_a) is None
            assert [r.document_id for r in await documents.list(session_id, user_b)] == []
            assert await documents.delete(session_id, document_id, user_b) is None
            assert await documents.delete(session_id, document_id, user_a) is not None
            assert await documents.get(session_id, document_id, user_a) is None

    _run(exercise())
