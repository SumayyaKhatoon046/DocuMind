import pathlib

import pytest

from app.errors import AppError
from app.security import integrity


def test_missing_key_is_refused(make_client):
    make_client(key=None)
    with pytest.raises(AppError) as e:
        integrity.get_signing_key()
    assert e.value.code == "INDEX_SIGNING_KEY_MISSING" and e.value.status_code == 503


@pytest.mark.parametrize("bad", ["REPLACE_WITH_OUTPUT_OF_THE_GENERATE_COMMAND", "short"])
def test_placeholder_or_short_key_is_refused(make_client, bad):
    make_client(key=bad)
    with pytest.raises(AppError) as e:
        integrity.get_signing_key()
    assert e.value.code == "INDEX_SIGNING_KEY_INVALID"


def test_sign_then_verify_ok(make_client, tmp_path):
    make_client()
    f = tmp_path / "chunks.json"
    f.write_text('{"a": 1}')
    integrity.sign_file(f)
    integrity.verify_file(f)  # no exception


def test_tampered_file_is_rejected(make_client, tmp_path):
    make_client()
    f = tmp_path / "chunks.json"
    f.write_text('{"a": 1}')
    integrity.sign_file(f)
    f.write_text('{"a": 2}')
    with pytest.raises(AppError) as e:
        integrity.verify_file(f)
    assert e.value.code == "INDEX_INTEGRITY_FAILED"
    assert "re-upload" in e.value.message


def test_missing_signature_is_rejected(make_client, tmp_path):
    make_client()
    f = tmp_path / "chunks.json"
    f.write_text("{}")
    with pytest.raises(AppError):
        integrity.verify_file(f)


def test_signature_from_other_key_is_rejected(make_client, tmp_path, monkeypatch):
    make_client(key="a" * 40)
    f = tmp_path / "x.bin"
    f.write_bytes(b"data")
    integrity.sign_file(f)
    from app.config import get_settings

    monkeypatch.setenv("INDEX_SIGNING_KEY", "b" * 40)
    get_settings.cache_clear()
    with pytest.raises(AppError):
        integrity.verify_file(f)


def test_codebase_never_uses_unsafe_deserialization():
    app_dir = pathlib.Path(__file__).resolve().parents[1] / "app"
    banned = ["import pickle", "pickle.load", "allow_dangerous_deserialization"]
    for py in app_dir.rglob("*.py"):
        text = py.read_text(encoding="utf-8")
        for word in banned:
            assert word not in text, f"{word!r} found in {py}"
