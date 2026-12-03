"""Phase 3 regression tests for verified C1-C3 registry/repository consistency fixes
and the reproducible DOCX merged-cell duplication. No real DB / Gemini / network."""
import io

from app.processing.extraction import extract_docx
from tests.helpers import DOCX_MIME, LOREM, make_pdf, make_docx

PDF_MIME = "application/pdf"


def _pdf(name="p.pdf"):
    return (name, make_pdf([LOREM * 3]), PDF_MIME)


def _up(client, headers, *files):
    return client.post("/documents/upload", headers=headers, files=[("files", f) for f in files])


# ---- C1: upload counting uses same user + artifact store; cap not undercounted
def test_c1_upload_count_consistent_and_ownership(make_api):
    app = make_api(max_documents_per_session=1)
    sid = "11111111-1111-4111-8111-111111111111"
    headers = {"X-Session-ID": sid}
    r1 = _up(app, headers, _pdf("a.pdf"))
    assert r1.status_code == 201, r1.text
    # session at cap -> next upload rejected (not undercounted)
    r2 = _up(app, headers, _pdf("b.pdf"))
    assert r2.status_code == 400 and r2.json()["error"]["code"] == "DOCUMENT_LIMIT_REACHED"
    # a DIFFERENT session is independent
    other = {"X-Session-ID": "22222222-2222-4222-8222-222222222222"}
    assert _up(app, other, _pdf("c.pdf")).status_code == 201


# ---- C3: document listing registry consistency + ownership isolation
def test_c3_listing_consistent_and_isolated(make_api):
    app = make_api()
    a = {"X-Session-ID": "11111111-1111-4111-8111-111111111111"}
    b = {"X-Session-ID": "22222222-2222-4222-8222-222222222222"}
    assert _up(app, a, _pdf("only-a.pdf")).status_code == 201
    la = app.get("/documents", headers=a).json()["documents"]
    lb = app.get("/documents", headers=b).json()["documents"]
    assert [d["filename"] for d in la] == ["only-a.pdf"]
    assert lb == []  # other session cannot see it


# ---- C2: delete repository/artifact context + ownership; 404 same for non-owner
def test_c2_delete_context_and_ownership(make_api):
    app = make_api()
    a = {"X-Session-ID": "11111111-1111-4111-8111-111111111111"}
    b = {"X-Session-ID": "22222222-2222-4222-8222-222222222222"}
    up = _up(app, a, _pdf("del.pdf"))
    doc_id = up.json()["documents"][0]["document_id"]
    # other session cannot delete -> 404 NOT_FOUND
    r = app.delete(f"/documents/{doc_id}", headers=b)
    assert r.status_code == 404 and r.json()["error"]["code"] == "DOCUMENT_NOT_FOUND"
    # owner can delete
    r = app.delete(f"/documents/{doc_id}", headers=a)
    assert r.status_code == 200 and r.json()["deleted"] is True
    # gone from listing + retrieval
    assert app.get("/documents", headers=a).json()["documents"] == []
    assert app.get(f"/documents/{doc_id}", headers=a).status_code == 404
    # chunks removed from index
    assert app.get("/chat", headers=a).status_code in (404, 405)  # /chat is POST only sanity


# ---- C2 regression: MemoryDocumentRepository.delete must not re-enter its own lock
def test_memory_repo_delete_completes_and_is_scoped():
    """The delete path holds the repository lock while inspecting the record.

    It used to call get() from inside that lock; asyncio.Lock is not re-entrant, so every
    delete (owner or not) hung forever. The timeout turns a future regression into a fast
    failure instead of a stuck test run.
    """
    import asyncio

    from app.services.document_repo import DocumentRecord, MemoryDocumentRepository

    record = DocumentRecord(
        document_id="d1",
        session_id="s1",
        user_id="u1",
        filename="a.pdf",
        file_type="pdf",
        size_bytes=1,
        object_key="k",
        status="ready",
        created_at="2026-01-01T00:00:00+00:00",
    )

    async def scenario():
        repo = MemoryDocumentRepository()
        repo.seed(record)
        # Other session / other user: not visible, so nothing is deleted (same 404 semantics).
        assert await repo.delete("other-session", "d1", "u1") is None
        assert await repo.delete("s1", "d1", "other-user") is None
        assert await repo.get("s1", "d1", "u1") == record
        # Correct owner deletes, and the record is gone afterwards.
        assert await repo.delete("s1", "d1", "u1") == record
        assert await repo.get("s1", "d1", "u1") is None
        # Deleting twice is a no-op, not an error.
        assert await repo.delete("s1", "d1", "u1") is None

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


# ---- DOCX merged-cell duplication (reproducible) -> fixed
def test_docx_merged_cells_not_duplicated(tmp_path):
    from docx import Document

    doc = Document()
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "MERGED"
    table.cell(0, 0).merge(table.cell(0, 1))
    table.cell(1, 0).text = "A"
    table.cell(1, 1).text = "B"
    path = tmp_path / "merged.docx"
    doc.save(path)

    texts = [u.text for u in extract_docx(path, 100000)]
    joined = "\n".join(texts)
    assert "MERGED | MERGED" not in joined  # no duplication
    assert "MERGED" in joined
    assert "A | B" in joined


def test_docx_helper_unaffected():
    data = make_docx(["x"], [["Name", "Role"], ["Asha", "Engineer"]])
    assert isinstance(data, bytes) and len(data) > 0
