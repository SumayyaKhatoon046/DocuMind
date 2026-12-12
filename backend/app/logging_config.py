"""Logging setup (Phase 4).

* Development: one readable line per message.
* Production (APP_ENV=production): one JSON object per line. Hosts like Render show these
  lines in the dashboard, and JSON is easy to search and filter later.
* Levels come from LOG_LEVEL (default INFO).

Safety rules for logs:
  * We never log API keys, the signing secret, document text or users' questions (the
    code simply does not pass them to the logger).
  * As a last line of defence, every log line is scrubbed: if the exact value of a secret
    ever sneaks into a message or a traceback, it is replaced by [REDACTED].
"""
import json
import logging
import sys
from datetime import datetime, timezone

from app.config import Settings, get_settings

LOGGER_NAME = "documind"
_REDACTED = "[REDACTED]"
_MIN_SECRET_LENGTH = 8  # shorter values would also match ordinary words, so they are skipped


def _secret_values() -> list[str]:
    """The current secret values (read fresh, so tests and restarts always see the right ones)."""
    settings = get_settings()
    values = [
        settings.google_api_key,
        settings.index_signing_key,
        settings.jwt_secret,
        settings.resend_api_key,
        settings.smtp_password,
        settings.database_url,
        settings.database_url_direct,
        settings.r2_access_key_id,
        settings.r2_secret_access_key,
    ]
    return [v.strip() for v in values if len(v.strip()) >= _MIN_SECRET_LENGTH]


def scrub(text: str) -> str:
    """Replace every secret value inside `text` by [REDACTED]."""
    for secret in _secret_values():
        text = text.replace(secret, _REDACTED)
    return text


class _PlainFormatter(logging.Formatter):
    """Development format. Scrubs secrets from the finished line (including tracebacks)."""

    def format(self, record: logging.LogRecord) -> str:
        return scrub(super().format(record))


class JsonFormatter(logging.Formatter):
    """Production format: {"time": ..., "level": ..., "logger": ..., "message": ..., "exception": ...}."""

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "time": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": scrub(record.getMessage()),
        }
        if record.exc_info:
            entry["exception"] = scrub(self.formatException(record.exc_info))
        # Structured security audit fields (app.security.audit) become top-level JSON
        # fields in production so they can be filtered without parsing the message.
        for field in ("security_event", "audit_outcome", "document_id"):
            value = getattr(record, field, None)
            if value:
                entry[field] = value
        return json.dumps(entry, ensure_ascii=False)


def configure_logging(settings: Settings | None = None) -> None:
    """Attach ONE handler to the "documind" logger. Safe to call many times."""
    settings = settings or get_settings()
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(settings.log_level)

    # Remove the handler we added on an earlier call (create_app() runs many times in tests).
    for handler in list(logger.handlers):
        if getattr(handler, "_documind_handler", False):
            logger.removeHandler(handler)

    handler = logging.StreamHandler(sys.stdout)
    handler._documind_handler = True  # marker so we can find our own handler again
    handler.setFormatter(
        JsonFormatter()
        if settings.is_production
        else _PlainFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )
    logger.addHandler(handler)

    # HTTP client libraries can log request URLs at INFO level. Keep them quiet.
    for noisy in ("httpx", "httpcore", "google_genai"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
