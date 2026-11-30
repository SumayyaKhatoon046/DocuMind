import tempfile

from fastapi import APIRouter

from app.config import get_settings
from app.errors import AppError
from app.security.integrity import key_status

router = APIRouter()


@router.get("/health")
def health():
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
