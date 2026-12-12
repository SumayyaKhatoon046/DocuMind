"""Batch 5 Group 3D: report-only orphan reconciliation.

Fixtures cover referenced objects, aged/recent uploads, session artifacts,
missing session pairs, malformed keys, and malformed input files. The script
must never print full keys by default and must contain no removal path.
"""
import importlib.util
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.storage.artifacts import SESSION_ARTIFACT_LABELS
from app.storage.keys import object_key, session_object_key

NOW = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
USER = str(uuid.uuid4())
USER2 = str(uuid.uuid4())
DOC = str(uuid.uuid4())
DOC2 = str(uuid.uuid4())
SESSION = str(uuid.uuid4())
KNOWN_SESSION = str(uuid.uuid4())


def _load():
    path = Path(__file__).resolve().parents[1] / "scripts" / "reconcile_orphans.py"
    spec = importlib.util.spec_from_file_location("reconcile_orphans", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def script():
    return _load()


def _db():
    return {
        "documents": [
            {"object_key": object_key(USER, DOC, "upload.pdf")},
        ],
        "sessions": [
            {"user_id": USER, "session_id": KNOWN_SESSION},
        ],
    }


def _objects():
    return [
        # referenced upload (old, but referenced wins)
        {"key": object_key(USER, DOC, "upload.pdf"), "last_modified": "2026-01-01T00:00:00Z", "size": 10},
        # aged unreferenced upload -> orphan candidate
        {"key": object_key(USER2, DOC2, "upload.docx"), "last_modified": "2026-09-01T00:00:00Z", "size": 28},
        # recent unreferenced upload -> recent_review
        {"key": object_key(USER2, DOC, "upload.pdf"), "last_modified": "2026-12-10T12:00:00Z", "size": 5},
        # aged session artifact for an unknown session -> session review, never candidate
        {"key": session_object_key(USER2, SESSION, "chunks.json"), "last_modified": "2026-01-01T00:00:00Z"},
        # complete referenced session-artifact set for the known session
        *(
            {"key": session_object_key(USER, KNOWN_SESSION, label), "last_modified": "2026-12-01T00:00:00Z"}
            for label in SESSION_ARTIFACT_LABELS
        ),
        # malformed shapes
        {"key": "../users/escape.pdf", "last_modified": "2026-01-01T00:00:00Z"},
        {"key": "users/not-a-uuid/documents/x/upload.pdf", "last_modified": "2026-01-01T00:00:00Z"},
        {"key": object_key(USER2, DOC2, "upload.pdf")},  # no timestamp
        "just-a-string-key",
        42,
    ]


def _by_reason(report, reason):
    return [e for e in report["entries"] if e["reason"] == reason]


def test_classifications(script):
    report = script.classify_objects(_objects(), _db(), NOW)
    counts = report["counts"]
    # 1 referenced upload + 6 referenced session artifacts
    assert counts["referenced"] == 7
    assert counts["orphan_candidate"] == 1
    assert counts["recent_review"] == 1
    assert counts["session_orphan_review"] == 1
    # traversal + bad uuid + missing timestamp + bare string + non-dict entry
    assert counts["unknown_shape"] == 5
    assert report["database_invalid_rows"] == 0
    assert report["pair_incomplete_sessions"] == []
    assert report["effective_min_age_days"] == 30


def test_min_age_is_clamped_to_conservative_30_days(script):
    report = script.classify_objects(_objects(), _db(), NOW, min_age_days=1)
    assert report["effective_min_age_days"] == 30
    assert report["counts"]["orphan_candidate"] == 1


def test_incomplete_session_pair_is_warned(script):
    objects = [
        {"key": session_object_key(USER, KNOWN_SESSION, "chunks.json"), "last_modified": "2026-12-01T00:00:00Z"},
    ]
    report = script.classify_objects(objects, _db(), NOW)
    assert report["counts"]["referenced"] == 1
    assert len(report["pair_incomplete_sessions"]) == 1
    assert report["pair_incomplete_sessions"][0]["present_artifacts"] == 1
    # No full session id in the report: only the fingerprint.
    assert KNOWN_SESSION not in json.dumps(report)


def test_report_never_contains_full_keys(script):
    report = script.classify_objects(_objects(), _db(), NOW)
    blob = json.dumps(report)
    for entry in _objects():
        key = entry["key"] if isinstance(entry, dict) else entry
        if isinstance(key, str) and key:
            assert key not in blob


def test_malformed_inputs_raise(script):
    with pytest.raises(ValueError):
        script.classify_objects({"not": "a list"}, _db(), NOW)
    with pytest.raises(ValueError):
        script.classify_objects([], {"documents": "nope"}, NOW)


def test_cli_malformed_json_exits_2(script, tmp_path, capsys):
    objects = tmp_path / "objects.json"
    objects.write_text("{bad json", encoding="utf-8")
    db = tmp_path / "db.json"
    db.write_text(json.dumps(_db()), encoding="utf-8")
    assert script.main(["--objects", str(objects), "--db", str(db)]) == 2


def test_cli_report_only_and_inputs_unchanged(script, tmp_path):
    objects = tmp_path / "objects.json"
    db = tmp_path / "db.json"
    objects.write_text(json.dumps(_objects()), encoding="utf-8")
    db.write_text(json.dumps(_db()), encoding="utf-8")
    before_o, before_db = objects.read_bytes(), db.read_bytes()
    out = tmp_path / "report.json"
    rc = script.main([
        "--objects", str(objects), "--db", str(db),
        "--now", "2026-12-11T12:00:00Z", "--output", str(out),
    ])
    assert rc == 0
    assert objects.read_bytes() == before_o and db.read_bytes() == before_db
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["counts"]["orphan_candidate"] == 1
    assert object_key(USER2, DOC2, "upload.docx") not in out.read_text(encoding="utf-8")


def test_duplicate_object_keys_ignored_and_future_timestamps_not_candidates(script):
    aged = {"key": object_key(USER2, DOC2, "upload.pdf"), "last_modified": "2026-01-01T00:00:00Z", "size": True}
    future = {"key": object_key(USER2, DOC, "upload.pdf"), "last_modified": "2027-01-01T00:00:00Z"}
    report = script.classify_objects([aged, dict(aged), future], _db(), NOW)
    assert report["duplicates_ignored"] == 1
    assert report["counts"]["orphan_candidate"] == 1
    assert report["counts"]["recent_review"] == 1
    candidate = _by_reason(report, "unreferenced_upload_aged")[0]
    assert candidate["size"] is None  # bool is not accepted as a size


def test_oversized_inputs_rejected(script, tmp_path, monkeypatch):
    monkeypatch.setattr(script, "MAX_INPUT_BYTES", 16)
    objects = tmp_path / "objects.json"
    objects.write_text(json.dumps(_objects()) + " " * 64, encoding="utf-8")
    db = tmp_path / "db.json"
    db.write_text(json.dumps(_db()), encoding="utf-8")
    assert script.main(["--objects", str(objects), "--db", str(db)]) == 2


def test_script_source_has_no_removal_or_connection_path():
    path = Path(__file__).resolve().parents[1] / "scripts" / "reconcile_orphans.py"
    source = path.read_text(encoding="utf-8")
    assert ".delete(" not in source
    assert "delete_document" not in source
    assert "ObjectStore" not in source
    assert "httpx" not in source and "psycopg" not in source and "boto" not in source.lower()
