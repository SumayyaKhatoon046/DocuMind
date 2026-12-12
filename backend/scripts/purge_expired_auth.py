"""Expired authentication-data retention REPORT (dry-run only).

Batch 5 Group 3D: this utility only *reports* how many expired sessions,
refresh tokens, email tokens, and used MFA recovery codes fall outside the
proposed retention windows. It reads an operator-supplied JSON export of
timestamps, prints a JSON report, and exits. It has no execution mode, opens
no database connection, imports no application settings, and never modifies
its input. A future execution interface would need separate owner approval.

The 30-day windows below are owner-selected proposed values (Batch 11 D-03a=A) selected for
report-only use; selecting the proposal does not authorize any purge or execution, which
would require separate owner approval. Boundary rule: a record is eligible only when its
relevant timestamp is strictly older than the cutoff (now - 30 days); a
timestamp exactly at the cutoff is retained.
"""
import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

RETENTION_DAYS = 30
DEFAULT_BATCH_SIZE = 500
MAX_INPUT_BYTES = 10 * 1024 * 1024
POLICY_STATUS = "owner-selected-proposed-report-only"
_IDENTITY_FIELDS = {
    "sessions": "id",
    "refresh_tokens": "token_hash",
    "email_tokens": "token_hash",
    "mfa_recovery_codes": "code_hash",
}


def read_json_export(path):
    """Load a JSON export, refusing oversized inputs before reading them."""
    if Path(path).stat().st_size > MAX_INPUT_BYTES:
        raise ValueError("input exceeds size limit")
    return json.loads(Path(path).read_text(encoding="utf-8"))


def parse_timestamp(value):
    """Parse an ISO-8601 timestamp to an aware UTC datetime. Raises ValueError."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("timestamp must be a non-empty ISO-8601 string")
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        # Never echo the offending value back (it may be operator-supplied data).
        raise ValueError("invalid ISO-8601 timestamp") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _eligible_session(record, cutoff):
    return parse_timestamp(record["expires_at"]) < cutoff


def _eligible_refresh(record, cutoff):
    return parse_timestamp(record["expires_at"]) < cutoff


def _eligible_email_token(record, cutoff):
    consumed = record.get("consumed_at")
    if consumed is not None:
        return parse_timestamp(consumed) < cutoff
    return parse_timestamp(record["expires_at"]) < cutoff


def _eligible_recovery_code(record, cutoff):
    used = record.get("used_at")
    return used is not None and parse_timestamp(used) < cutoff


_CATEGORY_RULES = {
    "sessions": _eligible_session,
    "refresh_tokens": _eligible_refresh,
    "email_tokens": _eligible_email_token,
    "mfa_recovery_codes": _eligible_recovery_code,
}


def build_report(data, now, retention_days=RETENTION_DAYS):
    """Count totals vs. retention-eligible records per category. Pure/report-only."""
    if not isinstance(data, dict):
        raise ValueError("input must be a JSON object")
    if retention_days < 0:
        raise ValueError("retention_days must be >= 0")
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    cutoff = now.astimezone(timezone.utc) - timedelta(days=retention_days)
    categories = {}
    for name, rule in _CATEGORY_RULES.items():
        records = data.get(name) or []
        if not isinstance(records, list):
            raise ValueError(f"{name} must be a list")
        seen = set()
        eligible = 0
        duplicates = 0
        unique_records = []
        for record in records:
            if not isinstance(record, dict):
                raise ValueError(f"{name} records must be objects")
            identity = record.get(_IDENTITY_FIELDS[name])
            if isinstance(identity, (str, int)) and not isinstance(identity, bool) and identity != "":
                if identity in seen:
                    duplicates += 1
                    continue
                seen.add(identity)
            unique_records.append(record)
        eligible = sum(1 for record in unique_records if rule(record, cutoff))
        categories[name] = {
            "total": len(unique_records),
            "eligible_for_future_purge": eligible,
            "retained": len(unique_records) - eligible,
            "duplicates_ignored": duplicates,
        }
    return {
        "mode": "dry-run-report-only",
        "policy_status": POLICY_STATUS,
        "retention_days": retention_days,
        "cutoff": cutoff.isoformat(timespec="seconds"),
        "categories": categories,
    }


def build_candidate_queries(cutoff_iso, batch_size):
    """Future-interface design artifact: bounded, parameterized candidate
    selectors. Printed only with --print-queries for operator review; this
    script never executes them (it opens no database connection at all)."""
    if not 1 <= batch_size <= 10000:
        raise ValueError("batch_size must be between 1 and 10000")
    shapes = [
        ("sessions", "SELECT id FROM auth_sessions WHERE expires_at < %s ORDER BY expires_at LIMIT %s"),
        ("refresh_tokens", "SELECT token_hash FROM refresh_tokens WHERE expires_at < %s ORDER BY expires_at LIMIT %s"),
        (
            "email_tokens",
            "SELECT token_hash FROM email_tokens "
            "WHERE (consumed_at IS NOT NULL AND consumed_at < %s) "
            "OR (consumed_at IS NULL AND expires_at < %s) "
            "ORDER BY COALESCE(consumed_at, expires_at) LIMIT %s",
        ),
        ("mfa_recovery_codes", "SELECT code_hash FROM mfa_recovery_codes WHERE used_at IS NOT NULL AND used_at < %s ORDER BY used_at LIMIT %s"),
    ]
    queries = []
    for name, sql in shapes:
        params = [cutoff_iso, cutoff_iso, batch_size] if name == "email_tokens" else [cutoff_iso, batch_size]
        queries.append({"name": name, "sql": sql, "params": params})
    return queries


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Report expired auth data beyond owner-selected proposed retention windows (dry-run only; no purge authorized)."
    )
    parser.add_argument("--input", required=True, help="Operator JSON export of auth timestamps")
    parser.add_argument("--now", default=None, help="ISO-8601 reference time (default: current UTC)")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
    parser.add_argument("--retention-days", type=int, default=RETENTION_DAYS)
    parser.add_argument("--print-queries", action="store_true", help="Include parameterized candidate queries in the report")
    parser.add_argument("--output", default=None, help="Write the JSON report to this file instead of stdout")
    args = parser.parse_args(argv)

    try:
        if not 1 <= args.batch_size <= 10000:
            raise ValueError("batch_size must be between 1 and 10000")
        if args.retention_days < 0:
            raise ValueError("retention_days must be >= 0")
        now = parse_timestamp(args.now) if args.now else datetime.now(timezone.utc)
        data = read_json_export(args.input)
        report = build_report(data, now, retention_days=args.retention_days)
        if args.print_queries:
            report["candidate_queries"] = build_candidate_queries(report["cutoff"], args.batch_size)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"error: could not build retention report ({type(exc).__name__})", file=sys.stderr)
        return 2

    text = json.dumps(report, indent=2, sort_keys=True)
    if args.output:
        Path(args.output).write_text(text + "\n", encoding="utf-8")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
