"""Batch 5 Group 3D: dry-run-only expired-auth retention report.

The utility must never delete, connect, or import application settings.
Proposed windows are labelled as such; boundary is strictly older-than-cutoff.
"""
import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

NOW = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)


def _load():
    path = Path(__file__).resolve().parents[1] / "scripts" / "purge_expired_auth.py"
    spec = importlib.util.spec_from_file_location("purge_expired_auth", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def script():
    return _load()


def _data():
    return {
        "sessions": [
            {"id": "old", "expires_at": "2026-10-01T12:00:00Z"},          # eligible
            {"id": "edge", "expires_at": "2026-11-11T12:00:00Z"},         # exactly cutoff -> retained
            {"id": "fresh", "expires_at": "2026-12-01T12:00:00Z"},        # retained
        ],
        "refresh_tokens": [
            {"token_hash": "a", "expires_at": "2026-11-10T11:59:59Z"},    # eligible (1s past cutoff)
            {"token_hash": "b", "expires_at": "2027-01-01T00:00:00Z"},
        ],
        "email_tokens": [
            {"expires_at": "2026-12-10T12:00:00Z", "consumed_at": "2026-10-15T12:00:00Z"},  # eligible via consumed
            {"expires_at": "2026-10-01T12:00:00Z", "consumed_at": None},                      # eligible via expiry
            {"expires_at": "2026-12-10T12:00:00Z", "consumed_at": "2026-12-01T12:00:00Z"},    # retained
        ],
        "mfa_recovery_codes": [
            {"used_at": "2026-10-20T12:00:00+00:00"},   # eligible
            {"used_at": None},                           # unused -> retained
            {"used_at": "2026-12-10T12:00:00Z"},         # retained
        ],
    }


def test_report_counts_and_boundaries(script):
    report = script.build_report(_data(), NOW)
    assert report["mode"] == "dry-run-report-only"
    assert report["policy_status"] == "owner-selected-proposed-report-only"
    assert report["cutoff"] == "2026-11-11T12:00:00+00:00"
    cats = report["categories"]
    assert cats["sessions"] == {"total": 3, "eligible_for_future_purge": 1, "retained": 2, "duplicates_ignored": 0}
    assert cats["refresh_tokens"] == {"total": 2, "eligible_for_future_purge": 1, "retained": 1, "duplicates_ignored": 0}
    assert cats["email_tokens"] == {"total": 3, "eligible_for_future_purge": 2, "retained": 1, "duplicates_ignored": 0}
    assert cats["mfa_recovery_codes"] == {"total": 3, "eligible_for_future_purge": 1, "retained": 2, "duplicates_ignored": 0}


def test_empty_data_reports_zeroes(script):
    report = script.build_report({}, NOW)
    for cat in report["categories"].values():
        assert cat == {"total": 0, "eligible_for_future_purge": 0, "retained": 0, "duplicates_ignored": 0}


def test_naive_timestamps_treated_as_utc(script):
    data = {"sessions": [{"expires_at": "2026-10-01T12:00:00"}]}
    report = script.build_report(data, NOW)
    assert report["categories"]["sessions"]["eligible_for_future_purge"] == 1


def test_invalid_timestamp_raises_without_echoing_value(script):
    with pytest.raises(ValueError) as exc:
        script.build_report({"sessions": [{"expires_at": "SENTINEL-BAD-TS"}]}, NOW)
    assert "SENTINEL-BAD-TS" not in str(exc.value)


def test_candidate_queries_are_parameterized_and_bounded(script):
    queries = script.build_candidate_queries("2026-11-11T12:00:00+00:00", 250)
    assert {q["name"] for q in queries} == {
        "sessions", "refresh_tokens", "email_tokens", "mfa_recovery_codes",
    }
    for query in queries:
        assert "%s" in query["sql"]
        assert "2026-11-11" not in query["sql"]  # values only ever travel as params
        assert query["params"][-1] == 250
    with pytest.raises(ValueError):
        script.build_candidate_queries("2026-11-11T12:00:00+00:00", 0)


def test_cli_dry_run_writes_report_and_never_touches_input(script, tmp_path, capsys):
    src = tmp_path / "export.json"
    src.write_text(json.dumps(_data()), encoding="utf-8")
    before = src.read_bytes()
    out = tmp_path / "report.json"
    rc = script.main([
        "--input", str(src), "--now", "2026-12-11T12:00:00Z",
        "--output", str(out), "--print-queries",
    ])
    assert rc == 0
    assert src.read_bytes() == before
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["categories"]["sessions"]["eligible_for_future_purge"] == 1
    assert len(report["candidate_queries"]) == 4


def test_cli_rejects_malformed_input(script, tmp_path):
    src = tmp_path / "bad.json"
    src.write_text("{not json", encoding="utf-8")
    assert script.main(["--input", str(src)]) == 2


def test_duplicate_records_are_ignored_once(script):
    data = {
        "sessions": [
            {"id": "dup", "expires_at": "2026-10-01T12:00:00Z"},
            {"id": "dup", "expires_at": "2026-10-01T12:00:00Z"},
            {"id": "other", "expires_at": "2026-12-01T12:00:00Z"},
        ]
    }
    cats = script.build_report(data, NOW)["categories"]["sessions"]
    assert cats == {"total": 2, "eligible_for_future_purge": 1, "retained": 1, "duplicates_ignored": 1}


def test_timezone_offset_boundary(script):
    data = {
        "sessions": [
            {"id": "edge", "expires_at": "2026-11-11T17:00:00+05:00"},   # == cutoff in UTC -> retained
            {"id": "past", "expires_at": "2026-11-11T16:59:59+05:00"},   # 1s past cutoff -> eligible
        ]
    }
    cats = script.build_report(data, NOW)["categories"]["sessions"]
    assert cats["eligible_for_future_purge"] == 1 and cats["retained"] == 1


def test_negative_retention_and_non_dict_records_rejected(script):
    with pytest.raises(ValueError):
        script.build_report({}, NOW, retention_days=-1)
    with pytest.raises(ValueError):
        script.build_report({"sessions": ["not-an-object"]}, NOW)


def test_oversized_input_rejected_before_parsing(script, tmp_path, monkeypatch):
    monkeypatch.setattr(script, "MAX_INPUT_BYTES", 16)
    src = tmp_path / "big.json"
    src.write_text('{"sessions": []} ' + " " * 64, encoding="utf-8")
    assert script.main(["--input", str(src), "--now", "2026-12-11T12:00:00Z"]) == 2


def test_script_source_has_no_execution_or_connection_path():
    path = Path(__file__).resolve().parents[1] / "scripts" / "purge_expired_auth.py"
    source = path.read_text(encoding="utf-8")
    assert "psycopg" not in source
    assert "app.config" not in source
    assert "--apply" not in source
    assert "DELETE FROM" not in source
    assert ".execute(" not in source
