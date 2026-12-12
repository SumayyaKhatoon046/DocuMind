"""POST /chat end to end. Gemini (embeddings AND text) is faked: no network, no key.

Fake embeddings are random-but-deterministic vectors, so 'relevance' is controlled by aiming
the question at a chunk's exact text (cosine similarity 1.0 with that chunk).
"""
import json

import pytest

from app.config import get_settings
from app.processing.errors import PipelineError
from app.rag import generation, vector_store
from app.services.paths import chunks_path
from tests.helpers import DOCX_MIME, LOREM, PDF_MIME, make_docx, make_pdf

PAGE1 = "Alpha policy: employees get 25 days of paid leave every year. " * 3
PAGE2 = "Beta policy: remote work needs written manager approval. " * 3
PDF = make_pdf([PAGE1, PAGE2])
DOCX = make_docx(["Gamma handbook: the office opens at nine in the morning. " * 3])


@pytest.fixture
def api(make_api):
    """Client with permissive retrieval settings (random fake vectors, so no score cut-off)."""
    return make_api(MIN_RELEVANCE_SCORE="-1", TOP_K="5")


def upload(client, headers, *files):
    r = client.post("/documents/upload", headers=headers, files=[("files", f) for f in files])
    assert r.status_code == 201, r.text
    return [d["document_id"] for d in r.json()["documents"]]


def ask(client, headers, question="What is the leave policy?"):
    return client.post("/chat", headers=headers, json={"question": question})


def assert_error(r, status, code):
    assert r.status_code == status, r.text
    body = r.json()
    assert set(body) == {"error"} and set(body["error"]) == {"code", "message"}
    assert body["error"]["code"] == code and body["error"]["message"]


def chunk_text(sid, doc_id, page=None):
    return next(c.text for c in vector_store.list_chunks(sid, doc_id) if page in (None, c.page_number))


# ------------------------------------------------------------------ session + question validation
def test_missing_and_invalid_session(api):
    assert_error(api.post("/chat", json={"question": "hi"}), 400, "MISSING_SESSION_ID")
    r = api.post("/chat", json={"question": "hi"}, headers={"X-Session-ID": "not-a-uuid"})
    assert_error(r, 400, "INVALID_SESSION_ID")
    v1 = "6f0f7a3a-7f3a-1f3a-8f3a-6f0f7a3a7f3a"  # a UUID, but version 1
    assert_error(api.post("/chat", json={"question": "hi"}, headers={"X-Session-ID": v1}), 400, "INVALID_SESSION_ID")


def test_session_is_checked_before_the_question(api):
    r = api.post("/chat", json={"question": ""})  # both are wrong: the session error wins
    assert_error(r, 400, "MISSING_SESSION_ID")


@pytest.mark.parametrize("body", [{}, {"question": None}, {"question": 123}, {"question": ["a"]},
                                   {"question": ""}, {"question": "   \n\t "}])
def test_invalid_questions(api, new_session, body):
    _, h = new_session()
    assert_error(api.post("/chat", headers=h, json=body), 422, "INVALID_QUESTION")


def test_question_length_limit_counts_trimmed_text(make_api, new_session, fake_query, fake_llm):
    client = make_api(MAX_QUESTION_LENGTH="20", MIN_RELEVANCE_SCORE="-1")
    sid, h = new_session()
    upload(client, h, ("a.pdf", PDF, PDF_MIME))
    fake_query.aim_at(PAGE1)
    assert ask(client, h, "  " + "x" * 20 + "  ").status_code == 200  # surrounding spaces do not count
    assert_error(ask(client, h, "x" * 21), 422, "INVALID_QUESTION")
    r = ask(client, h, "y" * 20)
    assert r.status_code == 200


def test_malformed_json_is_a_validation_error(api, new_session):
    _, h = new_session()
    r = api.post("/chat", headers={**h, "Content-Type": "application/json"}, content=b"{nope")
    assert_error(r, 422, "VALIDATION_ERROR")


def test_huge_chat_body_is_stopped_early(make_api, new_session):
    client = make_api(MAX_QUESTION_LENGTH="100")
    _, h = new_session()
    r = client.post("/chat", headers=h, json={"question": "x" * 50_000})
    assert_error(r, 413, "PAYLOAD_TOO_LARGE")


# ------------------------------------------------------------------ no documents / not ready
def test_no_documents(api, new_session, fake_query, fake_llm):
    _, h = new_session()
    assert_error(ask(api, h), 409, "NO_DOCUMENTS")
    assert fake_llm.messages == [] and fake_query.questions == []  # no Gemini call was made


def test_documents_still_processing(api, new_session, monkeypatch, fake_llm):
    async def never(*a, **k):  # processing never starts: status stays "uploaded"
        return None

    monkeypatch.setattr("app.services.documents.process_document", never)
    _, h = new_session()
    upload(api, h, ("a.pdf", PDF, PDF_MIME))
    assert_error(ask(api, h), 409, "DOCUMENTS_NOT_READY")
    assert fake_llm.messages == []


def test_only_failed_documents_counts_as_no_documents(api, new_session, monkeypatch, fake_llm):
    def boom(texts):
        raise PipelineError("EMBEDDING_SERVICE_ERROR", "down")

    monkeypatch.setattr("app.rag.embeddings.embed_documents", boom)
    _, h = new_session()
    upload(api, h, ("a.pdf", PDF, PDF_MIME))  # ends as "failed"
    assert_error(ask(api, h), 409, "NO_DOCUMENTS")


# ------------------------------------------------------------------ happy paths
def test_pdf_answer_with_page_sources(api, new_session, fake_query, fake_llm):
    sid, h = new_session()
    (doc_id,) = upload(api, h, ("policies.pdf", PDF, PDF_MIME))
    fake_query.aim_at(chunk_text(sid, doc_id, 1))
    fake_llm.reply = "Employees get 25 days of paid leave."
    r = ask(api, h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"answer", "sources"}
    assert body["answer"] == "Employees get 25 days of paid leave."
    first = body["sources"][0]
    assert set(first) == {"document_id", "document_name", "page", "snippet"}
    assert first["document_id"] == doc_id and first["document_name"] == "policies.pdf"
    assert first["page"] == 1 and "Alpha policy" in first["snippet"]
    assert len(first["snippet"]) <= 301
    pairs = [(s["document_id"], s["page"]) for s in body["sources"]]
    assert len(pairs) == len(set(pairs))  # one source per (document, page)
    assert body["sources"][0]["page"] == 1  # best match first
    assert fake_query.questions == ["What is the leave policy?"]  # the trimmed question was embedded


def test_sources_are_deduplicated_per_document_and_page(make_api, new_session, fake_query, fake_llm):
    # Small chunks so one page produces several chunks.
    client = make_api(MIN_RELEVANCE_SCORE="-1", TOP_K="10", CHUNK_SIZE="150", CHUNK_OVERLAP="20")
    sid, h = new_session()
    (doc_id,) = upload(client, h, ("big.pdf", make_pdf([LOREM * 6, LOREM * 6]), PDF_MIME))
    assert len(vector_store.list_chunks(sid, doc_id)) > 2
    fake_query.aim_at(vector_store.list_chunks(sid, doc_id)[0].text)
    body = ask(client, h).json()
    pairs = [(s["document_id"], s["page"]) for s in body["sources"]]
    assert len(pairs) == len(set(pairs)) and {p for _, p in pairs} <= {1, 2}
    # and the prompt really did contain more chunks than there are sources
    assert fake_llm.messages[0].count("[Excerpt ") > len(pairs)


def test_docx_sources_have_null_page_and_are_never_invented(api, new_session, fake_query, fake_llm):
    sid, h = new_session()
    (doc_id,) = upload(api, h, ("handbook.docx", DOCX, DOCX_MIME))
    fake_query.aim_at(chunk_text(sid, doc_id))
    r = ask(api, h, "When does the office open?")
    body = r.json()
    assert r.status_code == 200 and body["sources"]
    assert all(s["page"] is None and s["document_name"] == "handbook.docx" for s in body["sources"])
    assert "page:" not in fake_llm.messages[0]  # Gemini was not told a page number either


def test_docx_source_includes_section_and_snippet(api, new_session, fake_query, fake_llm):
    sid, h = new_session()
    (doc_id,) = upload(api, h, ("handbook.docx", DOCX, DOCX_MIME))
    fake_query.aim_at(chunk_text(sid, doc_id))
    body = ask(api, h, "When does the office open?").json()
    assert body["sources"], body
    first = body["sources"][0]
    assert first["section"] == "Paragraph 1"
    assert "Gamma handbook" in first["snippet"]
    assert "section: Paragraph 1" in fake_llm.messages[0]


def test_question_spanning_several_documents(api, new_session, fake_query, fake_llm):
    sid, h = new_session()
    pdf_id, docx_id = upload(api, h, ("a.pdf", PDF, PDF_MIME), ("b.docx", DOCX, DOCX_MIME))
    fake_query.aim_at(chunk_text(sid, pdf_id, 1))
    body = ask(api, h, "Compare the policies and the handbook").json()
    assert {s["document_id"] for s in body["sources"]} == {pdf_id, docx_id}
    prompt = fake_llm.messages[0]
    assert "file: a.pdf" in prompt and "file: b.docx" in prompt


def test_only_chunks_passed_to_gemini_become_sources(make_api, new_session, fake_query, fake_llm):
    client = make_api(MIN_RELEVANCE_SCORE="-1", TOP_K="1")
    sid, h = new_session()
    (doc_id,) = upload(client, h, ("a.pdf", PDF, PDF_MIME))
    fake_query.aim_at(chunk_text(sid, doc_id, 2))
    body = ask(client, h).json()
    assert [s["page"] for s in body["sources"]] == [2]
    assert fake_llm.messages[0].count("[Excerpt ") == 1


# ------------------------------------------------------------------ "not found" behaviour
def test_model_says_not_found_gives_exact_sentence_and_no_sources(api, new_session, fake_query, fake_llm):
    sid, h = new_session()
    (doc_id,) = upload(api, h, ("a.pdf", PDF, PDF_MIME))
    fake_query.aim_at(chunk_text(sid, doc_id, 1))
    for variant in [generation.FALLBACK_ANSWER, f'"{generation.FALLBACK_ANSWER}"',
                    generation.FALLBACK_ANSWER.replace("'", "\u2019") + "\n", generation.FALLBACK_ANSWER.rstrip(".")]:
        fake_llm.reply = variant
        r = ask(api, h)
        assert r.json() == {"answer": "I couldn't find this information in your uploaded documents.", "sources": []}


def test_nothing_relevant_skips_gemini(make_api, new_session, fake_query, fake_llm):
    client = make_api(MIN_RELEVANCE_SCORE="0.99", TOP_K="3")  # nothing will be this similar
    sid, h = new_session()
    upload(client, h, ("a.pdf", PDF, PDF_MIME))
    fake_query.aim_at("totally unrelated text")
    r = ask(client, h)
    assert r.status_code == 200
    assert r.json() == {"answer": generation.FALLBACK_ANSWER, "sources": []}
    assert fake_llm.messages == []  # saved a Gemini call


# ------------------------------------------------------------------ isolation + deleted documents
def test_deleted_document_can_never_be_returned(api, new_session, fake_query, fake_llm):
    sid, h = new_session()
    a, b = upload(api, h, ("a.pdf", PDF, PDF_MIME), ("b.docx", DOCX, DOCX_MIME))
    secret_text = chunk_text(sid, b)
    assert api.delete(f"/documents/{b}", headers=h).status_code == 200
    fake_query.aim_at(secret_text)  # aim straight at the deleted document's text
    body = ask(api, h).json()
    assert all(s["document_id"] == a for s in body["sources"])
    assert "Gamma handbook" not in fake_llm.messages[0]


def test_chunks_of_unregistered_documents_are_ignored(api, new_session, fake_query, fake_llm):
    """Even if vectors linger in the index for a document that is not in the registry."""
    from app.schemas import Chunk
    from tests.conftest import fake_vectors

    sid, h = new_session()
    upload(api, h, ("a.pdf", PDF, PDF_MIME))
    ghost = Chunk(document_id="00000000-0000-4000-8000-000000000000", filename="ghost.pdf",
                  page_number=1, chunk_index=0, char_count=11, text="ghost text!")
    dim = get_settings().embedding_dimensions
    vector_store.add_chunks(sid, [ghost], fake_vectors(["ghost text!"], dim))
    fake_query.aim_at("ghost text!")
    body = ask(api, h).json()
    assert "ghost" not in json.dumps(body).lower() and "ghost text" not in fake_llm.messages[0]


def test_sessions_are_isolated(api, new_session, fake_query, fake_llm):
    sid_a, ha = new_session()
    _, hb = new_session()
    (doc_id,) = upload(api, ha, ("a.pdf", PDF, PDF_MIME))
    fake_query.aim_at(chunk_text(sid_a, doc_id, 1))
    assert_error(ask(api, hb), 409, "NO_DOCUMENTS")  # B has nothing
    assert fake_llm.messages == []
    assert ask(api, ha).status_code == 200


# ------------------------------------------------------------------ integrity + failures
def test_tampered_index_is_refused(api, new_session, fake_query, fake_llm):
    sid, h = new_session()
    upload(api, h, ("a.pdf", PDF, PDF_MIME))
    path = chunks_path(sid)
    path.write_bytes(path.read_bytes().replace(b"Alpha", b"Evil!"))
    r = ask(api, h)
    # An untrustworthy required index fails closed with the safe, non-sensitive 503.
    assert_error(r, 503, "SEARCH_UNAVAILABLE")
    assert fake_llm.messages == [] and "Evil" not in r.text


def test_missing_signature_is_refused(api, new_session, fake_query, fake_llm):
    sid, h = new_session()
    upload(api, h, ("a.pdf", PDF, PDF_MIME))
    (chunks_path(sid).parent / "index.faiss.sig").unlink()
    assert_error(ask(api, h), 503, "SEARCH_UNAVAILABLE")


def test_missing_gemini_key(make_api, new_session, fake_llm):
    client = make_api(GOOGLE_API_KEY="")
    _, h = new_session()
    assert_error(ask(client, h), 503, "EMBEDDING_NOT_CONFIGURED")


@pytest.mark.parametrize("code,status,expected", [
    ("EMBEDDING_RATE_LIMITED", 429, "AI_RATE_LIMITED"),
    ("EMBEDDING_AUTH_FAILED", 502, "AI_AUTH_FAILED"),
    ("EMBEDDING_SERVICE_ERROR", 502, "AI_SERVICE_ERROR"),
    ("EMBEDDING_BAD_RESPONSE", 502, "AI_SERVICE_ERROR"),
])
def test_question_embedding_failures(api, new_session, fake_query, fake_llm, code, status, expected):
    _, h = new_session()
    upload(api, h, ("a.pdf", PDF, PDF_MIME))
    fake_query.error = PipelineError(code, "SECRET-DETAIL-api-key-xyz")
    r = ask(api, h)
    assert_error(r, status, expected)
    assert "SECRET-DETAIL" not in r.text and fake_llm.messages == []


@pytest.mark.parametrize("exc_code,status", [("AI_TIMEOUT", 504), ("AI_SERVICE_ERROR", 502), ("AI_RATE_LIMITED", 429)])
def test_gemini_generation_errors_pass_through(api, new_session, fake_query, fake_llm, monkeypatch, exc_code, status):
    from app.errors import AppError

    monkeypatch.setattr("app.rag.generation.time.sleep", lambda s: None)
    sid, h = new_session()
    (doc_id,) = upload(api, h, ("a.pdf", PDF, PDF_MIME))
    fake_query.aim_at(chunk_text(sid, doc_id, 1))
    fake_llm.reply = AppError(status, exc_code, "Fixed message.")
    assert_error(ask(api, h), status, exc_code)


def test_unexpected_crash_never_leaks_details(make_api, new_session, fake_query, fake_llm):
    from fastapi.testclient import TestClient

    client = make_api(MIN_RELEVANCE_SCORE="-1")
    sid, h = new_session()
    (doc_id,) = upload(client, h, ("a.pdf", PDF, PDF_MIME))
    fake_query.aim_at(chunk_text(sid, doc_id, 1))
    fake_llm.reply = RuntimeError("Traceback /home/secret/path GOOGLE_API_KEY=abc")
    safe = TestClient(client.app, raise_server_exceptions=False)  # return the 500 instead of re-raising
    r = safe.post("/chat", headers=h, json={"question": "hi"})
    assert_error(r, 500, "INTERNAL_ERROR")
    assert "secret" not in r.text and "Traceback" not in r.text and "GOOGLE_API_KEY" not in r.text


def test_existing_endpoints_still_work_next_to_chat(api, new_session):
    _, h = new_session()
    assert api.get("/health").json()["status"] == "ok"
    assert api.get("/documents", headers=h).json() == {"documents": []}
