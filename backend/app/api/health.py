import logging
import tempfile

from fastapi import APIRouter, Request

from app.auth.deps import get_repository
from app.config import get_settings
from app.errors import AppError
from app.security.integrity import key_status
from app.services.document_repo import get_document_repository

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
    """Readiness: the configured database is reachable and its schema can be checked."""
    auth_repository = await get_repository(request)
    document_repository = await get_document_repository(request)
    try:
        await auth_repository.ping()
        await document_repository.ping()
    except Exception:
        # Driver exceptions can contain connection details; never expose them.
        logger.warning("Readiness check failed (details withheld).")
        raise AppError(503, "NOT_READY", "The service is not ready yet.") from None
    return {"status": "ready"}
