"""Report-only object-store orphan reconciliation.

Batch 5 Group 3D: reads an operator-supplied object-key listing export and a
read-only database metadata export (both local JSON files), classifies every
listed key against the application's known key universe, and prints a
redacted JSON report. It connects to nothing, removes nothing, and has no
prefix-wide operation of any kind. Keys are identified in the report only by
a short SHA-256 fingerprint, never in full.

Classification order: database-referenced, then (for unreferenced keys with a
parseable timestamp) upload-shaped keys at least the minimum age old are
orphan candidates, younger ones require review, session-artifact-shaped keys
always require manual review, and everything else is an unknown shape.
"""
import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.storage.artifacts import SESSION_ARTIFACT_LABELS  # noqa: E402
from app.storage.keys import session_object_key, validate_key  # noqa: E402

_UUID4 = r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
_UPLOAD_RE = re.compile(rf"^users/({_UUID4})/documents/({_UUID4})/upload\.(pdf|docx)$")
_SESSION_RE = re.compile(rf"^users/({_UUID4})/sessions/({_UUID4})/([^/]+)$")
DEFAULT_MIN_AGE_DAYS = 30
MAX_INPUT_BYTES = 10 * 1024 * 1024


def read_json_export(path):
    """Load a JSON export, refusing oversized inputs before reading them."""
    if Path(path).stat().st_size > MAX_INPUT_BYTES:
        raise ValueError("input exceeds size limit")
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _fingerprint(key):
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


def _parse_timestamp(value):
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _entry_key(entry):
    if isinstance(entry, str):
        return entry, None, None
    if isinstance(entry, dict):
        key = entry.get("key") or entry.get("object_key")
        stamp = entry.get("last_modified") or entry.get("lastModified")
        size = entry.get("size")
        valid_size = size if isinstance(size, int) and not isinstance(size, bool) else None
        return key, stamp, valid_size
    return None, None, None


def _referenced_keys(db):
    """Exact known key universe from the database export: document object
    keys plus every session-artifact key derivable for each exported session."""
    referenced = set()
    invalid_rows = 0
    documents = db.get("documents") or []
    sessions = db.get("sessions") or []
    if not isinstance(documents, list) or not isinstance(sessions, list):
        raise ValueError("documents and sessions must be lists")
    for row in documents:
        key = row.get("object_key") if isinstance(row, dict) else None
        if isinstance(key, str) and key:
            referenced.add(key)
        else:
            invalid_rows += 1
    session_keys = {}
    for row in sessions:
        if not isinstance(row, dict):
            invalid_rows += 1
            continue
        user_id, session_id = row.get("user_id"), row.get("session_id")
        try:
            keys = {
                label: session_object_key(user_id, session_id, label)
                for label in SESSION_ARTIFACT_LABELS
            }
        except Exception:
            invalid_rows += 1
            continue
        session_keys[session_id] = keys
        referenced.update(keys.values())
    return referenced, session_keys, invalid_rows


def classify_objects(objects, db, now, min_age_days=DEFAULT_MIN_AGE_DAYS):
    if not isinstance(objects, list):
        raise ValueError("objects export must be a JSON list")
    if not isinstance(db, dict):
        raise ValueError("database export must be a JSON object")
    effective_min_age = max(DEFAULT_MIN_AGE_DAYS, int(min_age_days))
    referenced, session_keys, invalid_rows = _referenced_keys(db)
    present_keys = set()

    counts = {
        "referenced": 0,
        "orphan_candidate": 0,
        "recent_review": 0,
        "session_orphan_review": 0,
        "unknown_shape": 0,
    }
    entries = []

    def record(key_for_id, classification, reason, age_days, size):
        counts[classification] += 1
        entries.append(
            {
                "id": _fingerprint(key_for_id),
                "classification": classification,
                "reason": reason,
                "age_days": age_days,
                "size": size,
            }
        )

    duplicates_ignored = 0
    seen_keys = set()
    for entry in objects:
        key, stamp_raw, size = _entry_key(entry)
        if not isinstance(key, str) or not key:
            record("", "unknown_shape", "malformed_entry", None, None)
            continue
        if key in seen_keys:
            duplicates_ignored += 1
            continue
        seen_keys.add(key)
        present_keys.add(key)
        stamp = _parse_timestamp(stamp_raw)
        age_days = (
            round((now - stamp).total_seconds() / 86400.0, 1) if stamp else None
        )
        if key in referenced:
            record(key, "referenced", "database_reference", age_days, size)
            continue
        try:
            validate_key(key)
        except Exception:
            record(key, "unknown_shape", "invalid_key", age_days, size)
            continue
        if stamp is None:
            record(key, "unknown_shape", "missing_or_invalid_timestamp", None, size)
            continue
        if _UPLOAD_RE.fullmatch(key):
            if age_days >= effective_min_age:
                record(key, "orphan_candidate", "unreferenced_upload_aged", age_days, size)
            else:
                record(key, "recent_review", "unreferenced_upload_recent", age_days, size)
            continue
        session_match = _SESSION_RE.fullmatch(key)
        if session_match and session_match.group(3) in SESSION_ARTIFACT_LABELS:
            if age_days >= effective_min_age:
                record(key, "session_orphan_review", "unreferenced_session_artifact", age_days, size)
            else:
                record(key, "recent_review", "unreferenced_session_artifact_recent", age_days, size)
            continue
        record(key, "unknown_shape", "unrecognized_shape", age_days, size)

    pair_warnings = []
    for session_id, keys in session_keys.items():
        present = sum(1 for expected in keys.values() if expected in present_keys)
        if 0 < present < len(keys):
            pair_warnings.append(
                {"session_id": _fingerprint(session_id), "present_artifacts": present}
            )

    return {
        "mode": "report-only",
        "total_objects": len(objects),
        "effective_min_age_days": effective_min_age,
        "referenced_key_count": len(referenced),
        "database_invalid_rows": invalid_rows,
        "counts": counts,
        "duplicates_ignored": duplicates_ignored,
        "pair_incomplete_sessions": pair_warnings,
        "entries": entries,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Classify exported object keys against database metadata (report-only)."
    )
    parser.add_argument("--objects", required=True, help="JSON export of object keys/timestamps")
    parser.add_argument("--db", required=True, help="JSON export of documents/sessions metadata")
    parser.add_argument("--now", default=None, help="ISO-8601 reference time (default: current UTC)")
    parser.add_argument("--min-age-days", type=int, default=DEFAULT_MIN_AGE_DAYS)
    parser.add_argument("--output", default=None, help="Write the JSON report to this file instead of stdout")
    args = parser.parse_args(argv)

    try:
        now_text = args.now
        if now_text:
            now = _parse_timestamp(now_text)
            if now is None:
                raise ValueError("invalid --now timestamp")
        else:
            now = datetime.now(timezone.utc)
        objects = read_json_export(args.objects)
        db = read_json_export(args.db)
        report = classify_objects(objects, db, now, min_age_days=args.min_age_days)
    except (OSError, ValueError, TypeError) as exc:
        print(f"error: could not build orphan report ({type(exc).__name__})", file=sys.stderr)
        return 2

    text = json.dumps(report, indent=2, sort_keys=True)
    if args.output:
        Path(args.output).write_text(text + "\n", encoding="utf-8")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
