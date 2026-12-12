"""End-to-end API tests. Gemini is replaced by a fake embedder (see conftest.make_api).

FastAPI's TestClient waits for background tasks, so after an upload returns, processing has
already finished and the status is "ready" or "failed".
"""
import asyncio
import io
import threading

import pytest
from starlette.datastructures import Headers, UploadFile

from app.rag import vector_store
from app.rag.embeddings import EmbeddingError
from app.schemas import DocumentOut, DocumentStatus
from app.services import documents as service
from app.services.deletion import delete_owned_document
from app.services.locks import get_scope_gate
from app.services.paths import session_dir
from tests.helpers import DOCX_MIME, LOREM, PDF_MIME, make_docx, make_pdf, make_zip_bomb_docx

PDF = make_pdf([LOREM * 3, "Second page. " + LOREM * 2])
DOCX = make_docx([LOREM, LOREM * 2], [["Name", "Role"], ["Asha", "Engineer"]])


def up(client, headers, *files):
    """files: (name, bytes, mime) tuples"""
    return client.post(
        "/documents/upload", headers=headers, files=[("files", f) for f in files]
    )


def assert_error(r, status, code):
    assert r.status_code == status, r.text
    body = r.json()
    assert set(body) == {"error"} and set(body["error"]) == {"code", "message"}
    assert body["error"]["code"] == code
    assert body["error"]["message"]


# ------------------------------------------------------------------ happy paths
def test_pdf_upload_returns_201_then_becomes_ready(make_api, new_session):
    client, (sid, h) = make_api(), new_session()
    r = up(client, h, ("report.pdf", PDF, PDF_MIME))
    assert r.status_code == 201
    doc = r.json()["documents"][0]
    assert doc["filename"] == "report.pdf" and doc["file_type"] == "pdf" and doc["page_count"] == 2
    assert doc["status"] == "uploaded"

    s = client.get(f"/documents/{doc['document_id']}/status", headers=h)
    assert s.status_code == 200
    assert s.json()["status"] == "ready" and s.json()["error"] is None
    full = client.get(f"/documents/{doc['document_id']}", headers=h).json()["document"]
    assert full["chunk_count"] >= 2
    chunks = vector_store.list_chunks(sid, doc["document_id"])
    assert {c.page_number for c in chunks} == {1, 2}
    assert all(c.filename == "report.pdf" for c in chunks)


def test_docx_upload_ready_with_null_pages(make_api, new_session):
    client, (sid, h) = make_api(), new_session()
    r = up(client, h, ("notes.docx", DOCX, DOCX_MIME))
    assert r.status_code == 201
    doc_id = r.json()["documents"][0]["document_id"]
    doc = client.get(f"/documents/{doc_id}", headers=h).json()["document"]
    assert doc["status"] == "ready" and doc["page_count"] is None
    chunks = vector_store.list_chunks(sid, doc_id)
    assert chunks and all(c.page_number is None for c in chunks)
    assert chunks[0].paragraph_index == 0


def test_multiple_files_in_one_upload(make_api, new_session):
    client, (_, h) = make_api(), new_session()
    r = up(client, h, ("a.pdf", PDF, PDF_MIME), ("b.docx", DOCX, DOCX_MIME))
    assert r.status_code == 201 and len(r.json()["documents"]) == 2
    docs = client.get("/documents", headers=h).json()["documents"]
    assert [d["status"] for d in docs] == ["ready", "ready"]


def test_status_goes_through_processing(make_api, new_session, monkeypatch):
    client, (sid, h) = make_api(), new_session()
    seen = []

    def spy(texts):
        # runs while the document is being processed
        seen.append(service.list_documents(sid)[0].status)
        from tests.conftest import fake_vectors

        return fake_vectors(texts, 8)

    monkeypatch.setattr("app.rag.embeddings.embed_documents", spy)
    up(client, h, ("a.pdf", PDF, PDF_MIME))
    assert seen == [DocumentStatus.PROCESSING]
    assert service.list_documents(sid)[0].status == DocumentStatus.READY


def test_filename_is_sanitized_and_disk_path_is_server_generated(make_api, new_session, tmp_path):
    client, (sid, h) = make_api(), new_session()
    r = up(client, h, ("../../evil name.pdf", PDF, PDF_MIME))
    doc = r.json()["documents"][0]
    assert doc["filename"] == "evil name.pdf"
    stored = [p.name for p in (session_dir(sid) / "uploads").iterdir()]
    assert stored == [f"{doc['document_id']}.pdf"]
    assert not any("evil" in str(p) for p in tmp_path.rglob("*"))


# ------------------------------------------------------------------ rejected uploads
def test_invalid_type_415(make_api, new_session):
    client, (_, h) = make_api(), new_session()
    assert_error(up(client, h, ("a.txt", b"hello", "text/plain")), 415, "UNSUPPORTED_FILE_TYPE")


def test_wrong_mime_for_extension_415(make_api, new_session):
    client, (_, h) = make_api(), new_session()
    assert_error(up(client, h, ("a.pdf", PDF, "text/plain")), 415, "UNSUPPORTED_FILE_TYPE")


def test_spoofed_extension_415(make_api, new_session):
    client, (_, h) = make_api(), new_session()
    # plain text pretending to be a PDF
    assert_error(up(client, h, ("fake.pdf", b"just some text", PDF_MIME)), 415, "FILE_CONTENT_MISMATCH")
    # a real PDF pretending to be a Word file
    assert_error(up(client, h, ("fake.docx", PDF, DOCX_MIME)), 415, "FILE_CONTENT_MISMATCH")
    # a real Word file pretending to be a PDF
    assert_error(up(client, h, ("fake2.pdf", DOCX, PDF_MIME)), 415, "FILE_CONTENT_MISMATCH")


def test_oversize_file_413_and_nothing_left_behind(make_api, new_session):
    client, (sid, h) = make_api(), new_session()
    big = b"%PDF-1.4\n" + b"0" * 60_000  # limit in tests is ~52 KB
    r = up(client, h, ("big.pdf", big, PDF_MIME))
    assert_error(r, 413, "FILE_TOO_LARGE")
    assert "big.pdf" in r.json()["error"]["message"]
    uploads = session_dir(sid) / "uploads"
    assert not uploads.exists() or not list(uploads.iterdir())


def test_empty_file_400(make_api, new_session):
    client, (_, h) = make_api(), new_session()
    assert_error(up(client, h, ("empty.pdf", b"", PDF_MIME)), 400, "EMPTY_FILE")


def test_corrupt_files_422(make_api, new_session):
    client, (_, h) = make_api(), new_session()
    assert_error(up(client, h, ("bad.pdf", b"%PDF-1.4 not really", PDF_MIME)), 422, "CORRUPT_FILE")
    assert_error(up(client, h, ("bad.docx", b"PK\x03\x04 not really", DOCX_MIME)), 422, "CORRUPT_FILE")


def test_zip_bomb_docx_422(make_api, new_session):
    client, (_, h) = make_api(DOCX_MAX_UNCOMPRESSED_MB=1), new_session()
    bomb = make_zip_bomb_docx(3 * 1024 * 1024)
    assert len(bomb) < 52_000  # passes the upload size limit, so the ZIP check must catch it
    assert_error(up(client, h, ("bomb.docx", bomb, DOCX_MIME)), 422, "ZIP_BOMB_SUSPECTED")


def test_too_many_files_400(make_api, new_session):
    client, (_, h) = make_api(), new_session()
    files = [(f"{i}.pdf", PDF, PDF_MIME) for i in range(6)]
    assert_error(up(client, h, *files), 400, "TOO_MANY_FILES")


def test_single_file_production_limit_is_enforced(make_api, new_session):
    client, (_, h) = make_api(MAX_FILES_PER_UPLOAD=1), new_session()
    assert_error(up(client, h, ("a.pdf", PDF, PDF_MIME), ("b.pdf", PDF, PDF_MIME)), 400, "TOO_MANY_FILES")


def test_one_bad_file_cancels_the_whole_upload(make_api, new_session):
    client, (_, h) = make_api(), new_session()
    r = up(client, h, ("good.pdf", PDF, PDF_MIME), ("bad.txt", b"x", "text/plain"))
    assert_error(r, 415, "UNSUPPORTED_FILE_TYPE")
    assert client.get("/documents", headers=h).json() == {"documents": []}


def test_document_limit_per_session(make_api, new_session):
    client, (_, h) = make_api(MAX_DOCUMENTS_PER_SESSION=1), new_session()
    assert up(client, h, ("a.pdf", PDF, PDF_MIME)).status_code == 201
    assert_error(up(client, h, ("b.pdf", PDF, PDF_MIME)), 400, "DOCUMENT_LIMIT_REACHED")


@pytest.mark.parametrize("_run", range(10))
def test_concurrent_uploads_never_exceed_document_limit(make_api, new_session, monkeypatch, _run):
    """Deterministic race: all requests pass the unlocked pre-check before any registers."""
    make_api(MAX_DOCUMENTS_PER_SESSION=1)
    sid, _ = new_session()
    gate = threading.Barrier(4, timeout=10)
    calls = 0
    real_list = service.list_documents

    def gated_list(session_id, **kwargs):
        nonlocal calls
        calls += 1
        gate.wait()  # all four requests pass the unlocked pre-check together
        return real_list(session_id, **kwargs)

    monkeypatch.setattr(service, "list_documents", gated_list)

    def one_upload(n):
        return UploadFile(
            io.BytesIO(PDF),
            filename=f"{n}.pdf",
            headers=Headers({"content-type": PDF_MIME}),
        )

    async def race():
        return await asyncio.gather(
            *(service.save_uploads(sid, [one_upload(n)]) for n in range(4)),
            return_exceptions=True,
        )

    results = asyncio.run(race())
    successes = [r for r in results if not isinstance(r, BaseException)]
    errors = [r for r in results if isinstance(r, BaseException)]
    assert calls == 4, results
    assert len(successes) == 1 and len(errors) == 3
    assert all(getattr(e, "code", None) == "DOCUMENT_LIMIT_REACHED" for e in errors)
    assert len(real_list(sid)) == 1
    assert [p.name for p in (session_dir(sid) / "uploads").iterdir()] == [
        f"{successes[0][0].document_id}.pdf"
    ]


def test_missing_files_field_422(make_api, new_session):
    client, (_, h) = make_api(), new_session()
    assert_error(client.post("/documents/upload", headers=h), 422, "VALIDATION_ERROR")


def test_rate_limit_429(make_api, new_session):
    client, (_, h) = make_api(UPLOAD_RATE_LIMIT_PER_MINUTE=2), new_session()
    for _ in range(2):
        assert up(client, h, ("a.pdf", PDF, PDF_MIME)).status_code == 201
    assert_error(up(client, h, ("a.pdf", PDF, PDF_MIME)), 429, "RATE_LIMITED")


def test_rate_limit_is_per_session(make_api, new_session):
    client = make_api(UPLOAD_RATE_LIMIT_PER_MINUTE=1)
    _, h1 = new_session()
    _, h2 = new_session()
    assert up(client, h1, ("a.pdf", PDF, PDF_MIME)).status_code == 201
    assert up(client, h2, ("a.pdf", PDF, PDF_MIME)).status_code == 201


def test_missing_signing_key_503(make_api, new_session):
    client, (_, h) = make_api(key=None), new_session()
    assert_error(up(client, h, ("a.pdf", PDF, PDF_MIME)), 503, "INDEX_SIGNING_KEY_MISSING")


def test_missing_gemini_key_503(make_api, new_session):
    client, (_, h) = make_api(GOOGLE_API_KEY=""), new_session()
    assert_error(up(client, h, ("a.pdf", PDF, PDF_MIME)), 503, "EMBEDDING_NOT_CONFIGURED")


# ------------------------------------------------------------------ failures while processing
def test_scanned_pdf_ends_up_failed_with_ocr_message(make_api, new_session, fake_embed):
    client, (_, h) = make_api(), new_session()
    scanned = make_pdf(["", "", ""])
    r = up(client, h, ("scan.pdf", scanned, PDF_MIME))
    assert r.status_code == 201  # structurally a fine PDF; the problem is found while extracting
    doc = client.get(f"/documents/{r.json()['documents'][0]['document_id']}", headers=h).json()["document"]
    assert doc["status"] == "failed" and doc["error_code"] == "OCR_NOT_SUPPORTED"
    assert "OCR is not supported" in doc["error"]
    assert fake_embed.calls == []  # never reached Gemini


def test_gemini_rate_limit_marks_document_failed(make_api, new_session, monkeypatch):
    client, (_, h) = make_api(), new_session()

    def boom(texts):
        raise EmbeddingError("EMBEDDING_RATE_LIMITED", "Gemini is rate-limiting requests (HTTP 429).")

    monkeypatch.setattr("app.rag.embeddings.embed_documents", boom)
    r = up(client, h, ("a.pdf", PDF, PDF_MIME))
    assert r.status_code == 201
    s = client.get(f"/documents/{r.json()['documents'][0]['document_id']}/status", headers=h).json()
    assert s["status"] == "failed" and s["error_code"] == "EMBEDDING_RATE_LIMITED"
    assert "429" in s["error"] and "test-key-not-real" not in str(s)


def test_unexpected_error_is_reported_without_details(make_api, new_session, monkeypatch):
    client, (_, h) = make_api(), new_session()
    monkeypatch.setattr("app.rag.embeddings.embed_documents", lambda t: 1 / 0)
    doc_id = up(client, h, ("a.pdf", PDF, PDF_MIME)).json()["documents"][0]["document_id"]
    s = client.get(f"/documents/{doc_id}/status", headers=h).json()
    assert s["status"] == "failed" and s["error_code"] == "PROCESSING_FAILED"
    assert "division" not in s["error"]


def test_stale_processing_documents_are_marked_failed(make_api):
    make_api(PROCESSING_TIMEOUT_MINUTES=1)
    old = DocumentOut(
        document_id="d", filename="a.pdf", file_type="pdf", size_bytes=1,
        status=DocumentStatus.PROCESSING, created_at="2020-01-01T00:00:00+00:00",
        updated_at="2020-01-01T00:00:00+00:00",
    )
    assert service._expire_stale([old]) is True
    assert old.status == DocumentStatus.FAILED and old.error_code == "PROCESSING_INTERRUPTED"


# ------------------------------------------------------------------ list / get / delete
def test_list_get_and_status(make_api, new_session):
    client, (_, h) = make_api(), new_session()
    assert client.get("/documents", headers=h).json() == {"documents": []}
    ids = [up(client, h, (f"{n}.pdf", PDF, PDF_MIME)).json()["documents"][0]["document_id"] for n in "ab"]
    listed = client.get("/documents", headers=h).json()["documents"]
    assert [d["document_id"] for d in listed] == ids
    got = client.get(f"/documents/{ids[0]}", headers=h)
    assert got.status_code == 200 and got.json()["document"]["filename"] == "a.pdf"
    assert set(client.get(f"/documents/{ids[0]}/status", headers=h).json()) == {
        "document_id", "status", "error_code", "error"
    }


def test_delete_removes_file_vectors_and_registry_entry(make_api, new_session):
    client, (sid, h) = make_api(), new_session()
    a = up(client, h, ("a.pdf", PDF, PDF_MIME)).json()["documents"][0]["document_id"]
    b = up(client, h, ("b.docx", DOCX, DOCX_MIME)).json()["documents"][0]["document_id"]
    r = client.delete(f"/documents/{a}", headers=h)
    assert r.status_code == 200 and r.json() == {"deleted": True, "document_id": a}
    assert_error(client.get(f"/documents/{a}", headers=h), 404, "DOCUMENT_NOT_FOUND")
    assert [d["document_id"] for d in client.get("/documents", headers=h).json()["documents"]] == [b]
    assert [p.name for p in (session_dir(sid) / "uploads").iterdir()] == [f"{b}.docx"]
    assert {c.document_id for c in vector_store.list_chunks(sid)} == {b}
    assert_error(client.delete(f"/documents/{a}", headers=h), 404, "DOCUMENT_NOT_FOUND")


def test_delete_response_uses_canonical_document_id(make_api, new_session):
    client, (_, h) = make_api(), new_session()
    a = up(client, h, ("a.pdf", PDF, PDF_MIME)).json()["documents"][0]["document_id"]
    r = client.delete(f"/documents/{a.upper()}", headers=h)
    assert r.status_code == 200
    assert r.json() == {"deleted": True, "document_id": a}
    assert_error(client.get(f"/documents/{a}", headers=h), 404, "DOCUMENT_NOT_FOUND")


def test_delete_timeout_returns_409_and_keeps_the_document(make_api, new_session):
    client = make_api(DELETE_BARRIER_TIMEOUT_SECONDS="0.05")
    sid, h = new_session()
    doc_id = up(client, h, ("a.pdf", PDF, PDF_MIME)).json()["documents"][0]["document_id"]
    gate = get_scope_gate(sid)

    gate.acquire_activity()
    try:
        r = client.delete(f"/documents/{doc_id}", headers=h)
    finally:
        gate.release_activity()

    assert_error(r, 409, "DOCUMENT_BUSY")
    assert gate.waiting_count == 0 and gate.has_writer is False
    assert client.get(f"/documents/{doc_id}", headers=h).status_code == 200


def test_broken_scope_returns_503_on_every_artifact_path(make_api, new_session):
    client, (sid, h) = make_api(), new_session()
    doc_id = up(client, h, ("a.pdf", PDF, PDF_MIME)).json()["documents"][0]["document_id"]
    get_scope_gate(sid).mark_broken()

    assert_error(client.get("/documents", headers=h), 503, "SCOPE_INCONSISTENT")
    assert_error(client.get(f"/documents/{doc_id}", headers=h), 503, "SCOPE_INCONSISTENT")
    assert_error(client.delete(f"/documents/{doc_id}", headers=h), 503, "SCOPE_INCONSISTENT")


def test_deletion_waits_for_the_extraction_lease(make_api, new_session, monkeypatch):
    client, (sid, h) = make_api(), new_session()
    doc_id = up(client, h, ("a.pdf", PDF, PDF_MIME)).json()["documents"][0]["document_id"]
    record = service.list_documents(sid)[0]

    entered = threading.Event()
    release = threading.Event()

    def blocking_extract(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return []

    monkeypatch.setattr("app.processing.extraction.extract", blocking_extract)
    errors: list[BaseException] = []

    def run_extraction() -> None:
        try:
            service._extract_and_chunk(sid, record)
        except BaseException as exc:  # noqa: BLE001 - the test asserts deletion still succeeds
            errors.append(exc)

    thread = threading.Thread(target=run_extraction)
    thread.start()
    assert entered.wait(5)

    repository = client.app.state.document_repository
    artifacts = client.app.state.artifact_store

    async def scenario():
        task = asyncio.create_task(
            delete_owned_document(sid, doc_id, None, repository, artifacts)
        )
        await asyncio.sleep(0.1)
        assert not task.done(), "deletion ran while extraction held the activity lease"
        release.set()
        return await asyncio.wait_for(task, 10)

    assert asyncio.run(scenario()) == doc_id
    thread.join(5)
    assert not thread.is_alive()
    assert errors and errors[0].__class__.__name__ == "PipelineError"
    assert client.get(f"/documents/{doc_id}", headers=h).status_code == 404


# ------------------------------------------------------------------ session isolation & errors
def test_other_sessions_document_is_404_not_403(make_api, new_session):
    client = make_api()
    _, owner = new_session()
    _, stranger = new_session()
    doc_id = up(client, owner, ("a.pdf", PDF, PDF_MIME)).json()["documents"][0]["document_id"]
    for call in (client.get, client.delete):
        assert_error(call(f"/documents/{doc_id}", headers=stranger), 404, "DOCUMENT_NOT_FOUND")
    assert_error(client.get(f"/documents/{doc_id}/status", headers=stranger), 404, "DOCUMENT_NOT_FOUND")
    assert client.get("/documents", headers=stranger).json() == {"documents": []}
    # a made-up ID looks exactly the same as someone else's ID
    unknown = client.get("/documents/00000000-0000-4000-8000-000000000000", headers=stranger)
    assert unknown.json() == client.get(f"/documents/{doc_id}", headers=stranger).json()
    # and the owner still has it
    assert client.get(f"/documents/{doc_id}", headers=owner).status_code == 200


def test_malformed_document_id_is_404(make_api, new_session):
    client, (_, h) = make_api(), new_session()
    assert_error(client.get("/documents/not-a-uuid", headers=h), 404, "DOCUMENT_NOT_FOUND")


def test_session_header_is_required_on_every_route(make_api):
    client = make_api()
    calls = [
        client.get("/documents"),
        client.get("/documents/x"),
        client.get("/documents/x/status"),
        client.delete("/documents/x"),
        client.post("/documents/upload", files=[("files", ("a.pdf", PDF, PDF_MIME))]),
    ]
    for r in calls:
        assert_error(r, 400, "MISSING_SESSION_ID")
    assert_error(client.get("/documents", headers={"X-Session-ID": "../../etc"}), 400, "INVALID_SESSION_ID")


def test_tampered_registry_is_refused(make_api, new_session):
    client, (sid, h) = make_api(), new_session()
    up(client, h, ("a.pdf", PDF, PDF_MIME))
    reg = session_dir(sid) / "documents.json"
    reg.write_text(reg.read_text().replace("a.pdf", "hacked.pdf"))
    assert_error(client.get("/documents", headers=h), 500, "INDEX_INTEGRITY_FAILED")


def test_health_still_works(make_api):
    assert make_api().get("/health").json()["status"] == "ok"
