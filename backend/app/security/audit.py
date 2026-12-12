"""Structured security audit logging (Batch 1 Task 11).

Every security-relevant auth/account event emits one line on the ``documind.security``
logger::

    SECURITY_AUDIT event=login outcome=failure actor=<user-id|-> session=<id|-> reason=<code|->

In production the JSON formatter also lifts ``security_event``/``audit_outcome`` into
top-level fields, so log aggregators can filter on them directly.

Rules (enforced by construction, not by convention):
  * callers pass only internal event names, outcome labels, user/session UUIDs and short
    reason codes -- never emails, passwords, tokens, questions or document content;
  * every interpolated value is sanitized to a safe token alphabet, so a stray value
    cannot forge extra fields or inject newlines into the log stream.
"""
import logging
import re

logger = logging.getLogger("documind.security")

_UNSAFE = re.compile(r"[^A-Za-z0-9_.\-:]")
_MAX_VALUE_CHARS = 64


def _safe(value: object) -> str:
    text = _UNSAFE.sub("_", str(value or ""))[:_MAX_VALUE_CHARS]
    return text or "-"


def audit_event(
    event: str,
    outcome: str = "success",
    *,
    actor_id: str | None = None,
    session_id: str | None = None,
    reason: str | None = None,
    document_id: str | None = None,
) -> None:
    """Emit one structured audit line. Never raises: logging must not break the request."""
    try:
        extra = {
            "security_event": _safe(event),
            "audit_outcome": _safe(outcome),
        }
        if document_id is not None:
            extra["document_id"] = _safe(document_id)
        logger.info(
            "SECURITY_AUDIT event=%s outcome=%s actor=%s session=%s reason=%s document=%s",
            _safe(event),
            _safe(outcome),
            _safe(actor_id),
            _safe(session_id),
            _safe(reason),
            _safe(document_id),
            extra=extra,
        )
    except Exception:  # pragma: no cover - logging failure must never fail the request
        pass
