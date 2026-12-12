import asyncio
import logging
import tempfile
import time

from fastapi import APIRouter, Request

from app.auth.deps import get_repository
from app.config import get_settings
from app.errors import AppError
from app.security.integrity import key_status
from app.services.document_repo import get_document_repository
from app.storage.r2 import R2Client

logger = logging.getLogger("documind")
router = APIRouter()


@router.get("/health")
def health():
    """Liveness: the process is up and its local storage directory is writable."""
    settings = get_settings()
    try:
        settings.storage_path.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=settings.storage_path):
            pass
    except OSError:
        raise AppError(503, "STORAGE_UNAVAILABLE", "The server cannot write to its storage folder.")
    return {
        "status": "ok",
        "version": settings.app_version,
        # 'configured' | 'key_missing' | 'key_invalid'  (never the key itself)
        "index_integrity": key_status(),
    }


@router.get("/ready")
async def ready(request: Request):
    """Readiness: the configured database is reachable and its schema can be checked.

    The probe is public because Render's health check has no credentials. It is therefore
    cached for a short window (and single-flighted) so repeated requests cannot amplify
    database load. The checks stay read-only and never create or repair schema.
    """
    settings = get_settings()
    ttl = settings.ready_cache_seconds
    cache = getattr(request.app.state, "ready_cache", None)
    lock = getattr(request.app.state, "ready_lock", None)
    if cache is None:
        cache = {"checked_at": 0.0, "ok": None}
        request.app.state.ready_cache = cache
    if lock is None:
        lock = asyncio.Lock()
        request.app.state.ready_lock = lock

    def _cached(now: float) -> bool | None:
        if cache["ok"] is None or ttl <= 0:
            return None
        return cache["ok"] if now - cache["checked_at"] < ttl else None

    now = time.monotonic()
    cached = _cached(now)
    if cached is None:
        async with lock:
            now = time.monotonic()
            cached = _cached(now)
            if cached is None:
                try:
                    auth_repository = await get_repository(request)
                    document_repository = await get_document_repository(request)
                    await auth_repository.ping()
                    await document_repository.ping()
                    # Read-only: required tables must exist. Missing schema is "not ready",
                    # never a reason to create or repair it from a health probe.
                    if not await auth_repository.check_schema():
                        raise RuntimeError("required auth schema is missing")
                    if not await document_repository.check_schema():
                        raise RuntimeError("required document schema is missing")
                    cached = True
                except Exception:
                    # Driver exceptions can contain connection details; never expose them.
                    logger.warning("Readiness check failed (details withheld).")
                    cached = False
                cache["ok"] = cached
                cache["checked_at"] = time.monotonic()
    if not cached:
        raise AppError(503, "NOT_READY", "The service is not ready yet.")
    return {"status": "ready"}


@router.get("/ready/storage")
async def ready_storage(request: Request):
    """Object-storage availability, reported separately from ``/ready``.

    Disabled by default (``STORAGE_HEALTHCHECK_ENABLED=false``) and for the
    local backend. When enabled, one bounded single-attempt GET of a fixed
    non-existent key proves reachability and authorization (404 = ok); the
    result is cached and single-flighted so probes cannot amplify provider
    requests. ``/ready`` database semantics are unchanged by this endpoint.
    """
    settings = get_settings()
    if not settings.storage_healthcheck_enabled or settings.storage_backend != "r2":
        return {"status": "disabled"}

    ttl = settings.storage_probe_cache_seconds
    cache = getattr(request.app.state, "storage_probe_cache", None)
    lock = getattr(request.app.state, "storage_probe_lock", None)
    if cache is None:
        cache = {"checked_at": 0.0, "status": None}
        request.app.state.storage_probe_cache = cache
    if lock is None:
        lock = asyncio.Lock()
        request.app.state.storage_probe_lock = lock

    def _cached(now: float) -> str | None:
        if cache["status"] is None or ttl <= 0:
            return None
        return cache["status"] if now - cache["checked_at"] < ttl else None

    now = time.monotonic()
    status = _cached(now)
    if status is None:
        async with lock:
            now = time.monotonic()
            status = _cached(now)
            if status is None:
                try:
                    client = R2Client(settings)
                    status = await asyncio.to_thread(
                        client.probe, settings.storage_probe_timeout_seconds
                    )
                except Exception:
                    status = "unavailable"
                if status != "ok":
                    logger.warning("Storage probe degraded (reason=%s).", status)
                cache["status"] = status
                cache["checked_at"] = time.monotonic()
    if status != "ok":
        raise AppError(503, "STORAGE_NOT_READY", "Object storage is not ready.")
    return {"status": status}
