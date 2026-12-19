import asyncio
import io

import pytest
from starlette.datastructures import UploadFile

from app.errors import AppError
from app.security import uploads
from tests.helpers import DOCX_MIME, PDF_MIME, make_docx, make_pdf, make_zip_bomb_docx


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("../../etc/passwd", "passwd"),
        ("C:\\Users\\me\\report.pdf", "report.pdf"),
        ("my report (1).pdf", "my report (1).pdf"),
        ("", "document"),
        (None, "document"),
        ("..", "document"),
        ("bad<>|name?.pdf", "bad___name_.pdf"),
        ("evil\x00name.pdf", "evil_name.pdf"),
    ],
)
def test_sanitize_filename(raw, expected):
    assert uploads.sanitize_filename(raw) == expected


def test_sanitize_filename_limits_length_and_keeps_extension():
    name = uploads.sanitize_filename("a" * 500 + ".pdf")
    assert len(name) <= 100 and name.endswith(".pdf")


def test_declared_type_ok():
    assert uploads.validate_declared_type("a.PDF", PDF_MIME) == "pdf"
    assert uploads.validate_declared_type("a.docx", DOCX_MIME + "; charset=binary") == "docx"


@pytest.mark.parametrize(
    "name,mime",
    [("a.txt", "text/plain"), ("a.exe", PDF_MIME), ("a.pdf", "text/plain"), ("a.docx", PDF_MIME), ("a", PDF_MIME), ("a.pdf", None)],
)
def test_declared_type_rejected(name, mime):
    with pytest.raises(AppError) as e:
        uploads.validate_declared_type(name, mime)
    assert e.value.status_code == 415


def test_magic_bytes():
    uploads.check_magic_bytes("pdf", b"%PDF-1.7 ...")
    uploads.check_magic_bytes("docx", b"PK\x03\x04rest")
    for kind, head in [("pdf", b"PK\x03\x04"), ("docx", b"%PDF-1.4"), ("pdf", b"hello")]:
        with pytest.raises(AppError) as e:
            uploads.check_magic_bytes(kind, head)
        assert e.value.code == "FILE_CONTENT_MISMATCH"


def _upload(data: bytes) -> UploadFile:
    return UploadFile(io.BytesIO(data), filename="x.pdf")


def test_stream_to_disk_stops_at_limit_and_removes_partial_file(tmp_path):
    dest = tmp_path / "x.pdf"
    with pytest.raises(AppError) as e:
        asyncio.run(uploads.stream_to_disk(_upload(b"%PDF" + b"0" * 5000), dest, "pdf", 1000))
    assert e.value.status_code == 413 and not dest.exists()


def test_stream_to_disk_empty_and_wrong_content(tmp_path):
    dest = tmp_path / "x.pdf"
    with pytest.raises(AppError) as e:
        asyncio.run(uploads.stream_to_disk(_upload(b""), dest, "pdf", 1000))
    assert e.value.code == "EMPTY_FILE" and not dest.exists()
    with pytest.raises(AppError) as e:
        asyncio.run(uploads.stream_to_disk(_upload(b"hello world"), dest, "pdf", 1000))
    assert e.value.code == "FILE_CONTENT_MISMATCH" and not dest.exists()


def test_stream_to_disk_ok(tmp_path):
    dest = tmp_path / "ok.pdf"
    data = make_pdf(["hello there"])
    assert asyncio.run(uploads.stream_to_disk(_upload(data), dest, "pdf", 100_000)) == len(data)
    assert dest.read_bytes() == data


def test_default_upload_limit_is_10mb_and_configurable():
    from app.config import Settings

    settings = Settings(_env_file=None)
    assert settings.max_file_size_mb == 10
    assert settings.max_file_size_bytes == 10 * 1024 * 1024
    raised = Settings(_env_file=None, max_file_size_mb=12)
    assert raised.max_file_size_bytes == 12 * 1024 * 1024


def test_upload_size_warning_threshold_is_the_supported_ceiling():
    from app.config import Settings
    from app.startup_checks import find_production_warnings

    def warns(**overrides):
        values = {
            "app_env": "production",
            "storage_backend": "r2",
            "refresh_cookie_path": "/api/auth",
        }
        values.update(overrides)
        return any(
            "Upload limits are" in warning
            for warning in find_production_warnings(Settings(_env_file=None, **values))
        )

    assert not warns(max_file_size_mb=10, max_files_per_upload=1)
    assert warns(max_file_size_mb=11, max_files_per_upload=1)
    assert warns(max_file_size_mb=10, max_files_per_upload=2)


def _structure(kind, path, **over):
    args = dict(max_pdf_pages=50, docx_max_entries=1000, docx_max_uncompressed_bytes=100 * 1024 * 1024, docx_max_ratio=100)
    args.update(over)
    return uploads.check_structure(kind, path, **args)


def _forged_zero_compressed_docx() -> bytes:
    """A DOCX whose first ZIP entry claims 0 compressed bytes but a real uncompressed size."""
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", "<w:document/>")
    data = bytearray(buf.getvalue())
    central = bytes(data).find(b"PK\x01\x02")
    assert central >= 0
    data[central + 20 : central + 24] = b"\x00" * 4  # central directory: compressed size
    local = int.from_bytes(data[central + 42 : central + 46], "little")
    data[local + 18 : local + 22] = b"\x00" * 4  # local header: compressed size
    return bytes(data)


def test_structure_ok_for_real_files(tmp_path):
    (tmp_path / "a.pdf").write_bytes(make_pdf(["one", "two"]))
    (tmp_path / "a.docx").write_bytes(make_docx(["hello"]))
    assert _structure("pdf", tmp_path / "a.pdf") == 2
    assert _structure("docx", tmp_path / "a.docx") is None


def test_structure_rejects_damaged_files(tmp_path):
    (tmp_path / "bad.pdf").write_bytes(b"%PDF-1.4 garbage garbage")
    (tmp_path / "bad.docx").write_bytes(b"PK\x03\x04 garbage garbage")
    for kind in ("pdf", "docx"):
        with pytest.raises(AppError) as e:
            _structure(kind, tmp_path / f"bad.{kind}")
        assert e.value.status_code == 422 and e.value.code == "CORRUPT_FILE"


def test_zip_that_is_not_a_word_file_is_rejected(tmp_path):
    import zipfile

    f = tmp_path / "plain.docx"
    with zipfile.ZipFile(f, "w") as zf:
        zf.writestr("hello.txt", "hi")
    with pytest.raises(AppError) as e:
        _structure("docx", f)
    assert e.value.code == "CORRUPT_FILE"


def test_zip_bomb_rejected_without_unpacking(tmp_path):
    f = tmp_path / "bomb.docx"
    f.write_bytes(make_zip_bomb_docx(3 * 1024 * 1024))
    assert f.stat().st_size < 50_000  # tiny on disk...
    with pytest.raises(AppError) as e:
        _structure("docx", f, docx_max_uncompressed_bytes=1024 * 1024)  # ...but 3 MB when unpacked
    assert e.value.code == "ZIP_BOMB_SUSPECTED"
    with pytest.raises(AppError) as e:
        _structure("docx", f)  # default size limit is fine here, but the ratio is not
    assert e.value.code == "ZIP_BOMB_SUSPECTED"


def test_forged_zero_compressed_size_is_rejected(tmp_path):
    f = tmp_path / "forged.docx"
    f.write_bytes(_forged_zero_compressed_docx())
    with pytest.raises(AppError) as e:
        _structure("docx", f)
    assert e.value.status_code == 422 and e.value.code == "ZIP_BOMB_SUSPECTED"


def test_zip_with_too_many_entries_rejected(tmp_path):
    with pytest.raises(AppError) as e:
        f = tmp_path / "a.docx"
        f.write_bytes(make_docx(["x"]))
        _structure("docx", f, docx_max_entries=2)
    assert e.value.code == "ZIP_BOMB_SUSPECTED"
