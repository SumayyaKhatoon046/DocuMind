"""M-02: uploads are streamed once, validated in a temporary file, then replaced.

No upload bytes are read into memory, temporary names keep the real extension, and
failure paths leave neither a final file nor a .part file behind.
"""
import uuid
from pathlib import Path

from app.security import uploads
from app.services.paths import upload_path, uploads_dir
from tests.helpers import PDF_MIME, make_pdf

PDF = make_pdf(["A short document for upload validation."])


def _upload(client, headers, name="a.pdf", data=PDF, mime=PDF_MIME):
    return client.post(
        "/documents/upload",
        headers=headers,
        files=[("files", (name, data, mime))],
    )


def test_upload_never_reads_the_whole_file_into_memory(monkeypatch, make_api, new_session):
    original = Path.read_bytes

    def forbidden(self):
        if self.suffix.lower() in {".pdf", ".docx"}:
            raise AssertionError("upload bytes must not be read into memory")
        return original(self)

    monkeypatch.setattr(Path, "read_bytes", forbidden)
    session_id, headers = new_session()

    response = _upload(make_api(), headers)

    assert response.status_code == 201, response.text
    files = list(uploads_dir(session_id).iterdir())
    assert len(files) == 1
    assert files[0].suffix == ".pdf"
    assert not any(".part." in path.name for path in files)


def test_temporary_file_keeps_the_real_extension(monkeypatch, make_api, new_session):
    seen = []
    real = uploads.stream_to_disk

    async def recording(upload, dest, kind, max_bytes):
        seen.append(dest)
        return await real(upload, dest, kind, max_bytes)

    monkeypatch.setattr(uploads, "stream_to_disk", recording)
    session_id, headers = new_session()

    response = _upload(make_api(), headers)

    assert response.status_code == 201, response.text
    assert len(seen) == 1
    assert seen[0].name.endswith(".part.pdf")
    assert seen[0].suffix == ".pdf"


def test_failed_validation_removes_the_temporary_file(make_api, new_session):
    session_id, headers = new_session()

    response = _upload(
        make_api(),
        headers,
        data=b"%PDF-1.4\nthis is not a valid pdf\n",
    )

    assert response.status_code == 422
    directory = uploads_dir(session_id)
    assert not directory.exists() or not list(directory.iterdir())


def test_an_existing_final_file_is_never_overwritten(monkeypatch, make_api, new_session):
    client = make_api()
    session_id, headers = new_session()
    document_id = uuid.UUID("11111111-1111-4111-8111-111111111111")
    monkeypatch.setattr("app.services.documents.uuid.uuid4", lambda: document_id)

    dest = upload_path(session_id, str(document_id), "pdf")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"unrelated original bytes")

    response = _upload(client, headers)

    assert response.status_code == 500, response.text
    assert response.json()["error"]["code"] == "STORAGE_CONFLICT"
    assert dest.read_bytes() == b"unrelated original bytes"
    assert not any(".part." in path.name for path in uploads_dir(session_id).iterdir())
