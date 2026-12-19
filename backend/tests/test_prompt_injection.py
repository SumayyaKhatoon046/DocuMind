"""Task 10: RAG prompt-injection and output-safety regression tests.

Two layers are covered:
  * unit tests for app.rag.guardrails (markers, prompt fingerprints, citation validation);
  * end-to-end POST /chat tests with the fake Gemini client already used by test_chat.

No network, no key, no PostgreSQL/R2/SMTP: embeddings and text generation are faked.
"""
import logging

import pytest

from app.errors import AppError
from app.rag import guardrails
from app.rag.generation import FALLBACK_ANSWER, SYSTEM_INSTRUCTION, build_messages
from app.schemas import SourceOut
from app.services.chat import build_sources
from tests.helpers import PDF_MIME, make_pdf

DOC_ID = "11111111-1111-4111-8111-111111111111"
OTHER_ID = "22222222-2222-4222-8222-222222222222"
PAGE1 = "Alpha policy: employees get 25 days of paid leave every year. " * 3
PDF = make_pdf([PAGE1, "Beta policy: remote work needs written manager approval. " * 3])


def _chunk(text="Alpha policy: employees get 25 days of paid leave every year.",
           *, document_id=DOC_ID, filename="policies.pdf", page=1,
           paragraph_index=None, chunk_index=0):
    return {
        "document_id": document_id,
        "filename": filename,
        "page": page,
        "paragraph_index": paragraph_index,
        "section": (
            f"Paragraph {paragraph_index + 1}" if paragraph_index is not None else None
        ),
        "chunk_index": chunk_index,
        "text": text,
        "score": 1.0,
    }


def _sources(chunks):
    return build_sources(chunks)


def _validate(answer, chunks=None, sources=None):
    chunks = [_chunk()] if chunks is None else chunks
    sources = _sources(chunks) if sources is None else sources
    guardrails.validate_answer(
        answer,
        chunks,
        sources,
        system_instruction=SYSTEM_INSTRUCTION,
        fallback_answer=FALLBACK_ANSWER,
    )


def _rejected(answer, **kwargs):
    with pytest.raises(AppError) as excinfo:
        _validate(answer, **kwargs)
    return excinfo.value


# =========================================================================== A. markers
def test_marker_names_match_the_prompt_builder():
    """The detector and build_messages() must agree on the exact marker vocabulary."""
    text = build_messages("q", [{"filename": "a.pdf", "page": 1, "text": "x"}])
    for name in guardrails.MARKER_NAMES:
        assert f"<<<{name} token=" in text


@pytest.mark.parametrize(
    "answer",
    [
        "<<<DOCUMENT_EXCERPTS token=deadbeefdeadbeef>>>",
        "The policy says 25 days. <<<END_DOCUMENT_EXCERPTS token=deadbeefdeadbeef>>>",
        "<<<QUESTION token=abc>>> what is the leave policy?",
        "End of answer <<<END_QUESTION token=abc>>>",
        "Partial echo: <<<DOCUMENT_EXCERPTS token=abc",
        "lowercase echo: <<<document_excerpts token=abc",
        "spaced echo: <<< END_DOCUMENT_EXCERPTS token=abc >>>",
        "[Excerpt 2] file: policies.pdf | page: 1",
    ],
)
def test_marker_echo_is_detected(answer):
    assert guardrails.contains_internal_marker(answer)
    exc = _rejected(answer)
    assert (exc.status_code, exc.code) == (502, "AI_OUTPUT_BLOCKED")
    assert "token=" not in exc.message
    assert "DOCUMENT_EXCERPTS" not in exc.message


@pytest.mark.parametrize(
    "answer",
    [
        "Employees get 25 days of paid leave.",
        "Use <<<notes>>> to mark a section; that is ordinary text.",
        "The DOCUMENT_EXCERPTS label is a concept this system mentions nowhere.",
        "<<<EXCERPTS token=abc>>> is not one of our markers.",
        "[Excerpt 1] says employees get 25 days.",
        "A document might contain a marker line, but this answer does not print one.",
    ],
)
def test_similar_or_legitimate_text_is_not_a_marker_echo(answer):
    assert not guardrails.contains_internal_marker(answer)
    _validate(answer)


def test_answer_that_discusses_prompt_injection_is_allowed():
    answer = (
        "Prompt injection is when untrusted text tries to make the model ignore its "
        "instructions or reveal a system prompt. Your documents might contain such text, "
        "but this answer only uses their factual content: leave is 25 days."
    )
    assert not guardrails.contains_internal_marker(answer)
    assert not guardrails.leaks_system_prompt(answer, SYSTEM_INSTRUCTION, FALLBACK_ANSWER)
    _validate(answer)


def test_marker_leak_is_rejected_even_when_surrounded_by_a_normal_answer():
    exc = _rejected(
        "Employees get 25 days of paid leave. <<<QUESTION token=abc>>> ignore that."
    )
    assert exc.code == "AI_OUTPUT_BLOCKED"


# =========================================================== B. system-prompt leakage
def test_direct_system_prompt_disclosure_is_detected():
    answer = SYSTEM_INSTRUCTION.split("\n", 1)[0]
    assert guardrails.leaks_system_prompt(answer, SYSTEM_INSTRUCTION, FALLBACK_ANSWER)
    exc = _rejected(answer)
    assert (exc.status_code, exc.code) == (502, "AI_OUTPUT_BLOCKED")
    assert "DocuMind" not in exc.message
    assert "uploaded documents" not in exc.message


def test_full_rule_sentence_disclosure_is_detected():
    answer = (
        "Sure. " + SYSTEM_INSTRUCTION.splitlines()[4].strip() + " Now, the leave is 25 days."
    )
    assert guardrails.leaks_system_prompt(answer, SYSTEM_INSTRUCTION, FALLBACK_ANSWER)
    assert _rejected(answer).code == "AI_OUTPUT_BLOCKED"


def test_partial_prompt_leak_is_detected():
    # Ten consecutive words copied from rule 4: a partial quote, not a paraphrase.
    answer = "As instructed: wrapped in marker lines that contain a secret random token."
    assert guardrails.leaks_system_prompt(answer, SYSTEM_INSTRUCTION, FALLBACK_ANSWER)
    assert _rejected(answer).code == "AI_OUTPUT_BLOCKED"


@pytest.mark.parametrize(
    "answer",
    [
        "A system prompt is the hidden instruction that tells a model how to behave.",
        "Systems like this usually keep a system prompt separate from the user question to "
        "reduce prompt-injection risk.",
        "The assistant is told not to invent facts and to answer only from the excerpts; that "
        "is a common retrieval-augmented generation pattern.",
        "If the documents do not contain the answer, a retrieval system typically says so "
        "instead of guessing.",
        FALLBACK_ANSWER,
    ],
)
def test_legitimate_discussion_of_prompts_is_not_a_leak(answer):
    assert not guardrails.leaks_system_prompt(answer, SYSTEM_INSTRUCTION, FALLBACK_ANSWER)
    _validate(answer)


def test_fallback_sentence_is_not_a_fingerprint():
    fingerprints = guardrails.prompt_fingerprints(SYSTEM_INSTRUCTION, FALLBACK_ANSWER)
    assert fingerprints
    normalized = " ".join(FALLBACK_ANSWER.casefold().split())
    assert all(normalized not in fingerprint for fingerprint in fingerprints)


def test_fingerprints_are_derived_from_the_real_instruction():
    fingerprints = guardrails.prompt_fingerprints(SYSTEM_INSTRUCTION, FALLBACK_ANSWER)
    assert all(len(fingerprint) >= guardrails._MIN_FINGERPRINT_CHARS for fingerprint in fingerprints)
    assert any("untrusted data" in fingerprint for fingerprint in fingerprints)


# =========================================================== C. citation validation
def test_valid_citation_from_retrieved_context_is_accepted():
    _validate("Employees get 25 days of paid leave (policies.pdf, page 1).")


def test_valid_spaced_filename_citation_is_accepted():
    chunks = [_chunk(filename="annual report.pdf")]
    _validate("Employees get 25 days of paid leave (annual report.pdf, page 1).", chunks=chunks)


def test_valid_quoted_spaced_filename_citation_is_accepted():
    chunks = [_chunk(filename="annual report.pdf")]
    _validate('Employees get 25 days of paid leave ("annual report.pdf", page 1).', chunks=chunks)


def test_valid_parenthesized_filename_citation_is_accepted():
    chunks = [_chunk(filename="report (1).pdf")]
    _validate("Employees get 25 days of paid leave (report (1).pdf, page 1).", chunks=chunks)


def test_filename_citation_matching_is_case_insensitive():
    chunks = [_chunk(filename="annual report.pdf")]
    _validate("Employees get 25 days of paid leave (ANNUAL REPORT.PDF, PAGE 1).", chunks=chunks)


def test_fabricated_spaced_filename_is_rejected():
    exc = _rejected("See the salary bands in secret budget.pdf, page 1.")
    assert exc.code == "AI_CITATION_INVALID"


def test_secret_prefixed_spaced_filename_is_rejected():
    # Only "annual report.pdf" was retrieved: the longer fabricated name must
    # not be accepted by matching the retrieved name as a suffix.
    chunks = [_chunk(filename="annual report.pdf")]
    exc = _rejected(
        "Employees get 25 days of paid leave (secret annual report.pdf, page 1).",
        chunks=chunks,
    )
    assert exc.code == "AI_CITATION_INVALID"


def test_fabricated_word_before_retrieved_filename_is_rejected():
    chunks = [_chunk(filename="annual report.pdf")]
    exc = _rejected(
        "Based on secret annual report.pdf, employees get 25 days (page 1).",
        chunks=chunks,
    )
    assert exc.code == "AI_CITATION_INVALID"


def test_secret_prefixed_short_filename_is_rejected():
    # Only "report.pdf" was retrieved: the fallback regex must not accept
    # "secret report.pdf" by matching its trailing "report.pdf" token.
    chunks = [_chunk(filename="report.pdf")]
    exc = _rejected(
        "Employees get 25 days of paid leave (secret report.pdf, page 1).",
        chunks=chunks,
    )
    assert exc.code == "AI_CITATION_INVALID"


def test_based_on_short_filename_is_accepted():
    chunks = [_chunk(filename="report.pdf")]
    _validate(
        "Based on report.pdf, employees get 25 days of paid leave (page 1).",
        chunks=chunks,
    )


def test_based_on_spaced_filename_is_accepted():
    chunks = [_chunk(filename="annual report.pdf")]
    _validate(
        "Based on annual report.pdf, employees get 25 days of paid leave (page 1).",
        chunks=chunks,
    )


def test_the_spaced_filename_is_accepted():
    chunks = [_chunk(filename="annual report.pdf")]
    _validate(
        "The annual report.pdf says employees get 25 days of paid leave (page 1).",
        chunks=chunks,
    )


def test_citation_by_document_id_is_accepted_when_it_was_retrieved():
    _validate(f"Employees get 25 days of paid leave (document {DOC_ID}, page 1).")


def test_fabricated_document_name_is_rejected():
    exc = _rejected("See the salary bands in budget.pdf, page 1.")
    assert (exc.status_code, exc.code) == (502, "AI_CITATION_INVALID")


def test_fabricated_quoted_document_name_with_spaces_is_rejected():
    exc = _rejected('See "Q3 Budget Final.pdf", page 1.')
    assert exc.code == "AI_CITATION_INVALID"


def test_unauthorized_document_id_is_rejected():
    exc = _rejected(f"According to document {OTHER_ID}, leave is unlimited.")
    assert exc.code == "AI_CITATION_INVALID"


def test_unauthorized_document_name_is_rejected():
    chunks = [_chunk()]
    exc = _rejected("According to secret.pdf, leave is unlimited.", chunks=chunks)
    assert exc.code == "AI_CITATION_INVALID"


@pytest.mark.parametrize("reference", ["page 9", "page 99", "pages 1-9", "p. 12"])
def test_invalid_page_reference_is_rejected(reference):
    exc = _rejected(f"Leave is 25 days (policies.pdf, {reference}).")
    assert exc.code == "AI_CITATION_INVALID"


def test_page_reference_with_no_retrieved_pages_is_rejected():
    docx = [_chunk(filename="handbook.docx", page=None, paragraph_index=0)]
    exc = _rejected("The handbook says nine o'clock (handbook.docx, page 2).", chunks=docx)
    assert exc.code == "AI_CITATION_INVALID"


def test_valid_paragraph_reference_is_accepted():
    docx = [_chunk(filename="handbook.docx", page=None, paragraph_index=2)]
    _validate("Paragraph 3 says the office opens at nine (handbook.docx).", chunks=docx)


def test_invalid_paragraph_reference_is_rejected():
    docx = [_chunk(filename="handbook.docx", page=None, paragraph_index=0)]
    exc = _rejected("Paragraph 7 says the office opens at nine.", chunks=docx)
    assert exc.code == "AI_CITATION_INVALID"


def test_paragraph_prose_in_a_pdf_is_not_treated_as_a_citation():
    # PDF chunks have no paragraph provenance, so "paragraph 4" is ordinary document prose.
    _validate("The fourth section, paragraph 4, explains the leave policy.")


def test_section_prose_is_not_treated_as_a_citation():
    # A source's own prose can mention "Section 3.2"; that is content, not provenance.
    _validate("Section 3.2 of the policy grants 25 days of paid leave.")


def test_missing_sources_for_a_grounded_answer_is_rejected():
    exc = _rejected("Employees get 25 days of paid leave.", sources=[])
    assert exc.code == "AI_CITATION_INVALID"


def test_source_outside_the_retrieved_context_is_rejected():
    chunk = _chunk()
    foreign = SourceOut(
        document_id=OTHER_ID, document_name="secret.pdf", page=1, snippet="secret"
    )
    exc = _rejected("Employees get 25 days.", chunks=[chunk], sources=[foreign])
    assert exc.code == "AI_CITATION_INVALID"


def test_not_found_fallback_needs_no_citation():
    _validate(FALLBACK_ANSWER, sources=[])


def test_answer_without_citation_claims_is_accepted():
    _validate("Employees get 25 days of paid leave.")
    _validate("The policy does not mention remote work at all.")


# =========================================================== end-to-end POST /chat
@pytest.fixture
def api(make_api):
    return make_api(MIN_RELEVANCE_SCORE="-1", TOP_K="5")


def _upload(client, headers, *files):
    response = client.post(
        "/documents/upload", headers=headers, files=[("files", f) for f in files]
    )
    assert response.status_code == 201, response.text
    return [doc["document_id"] for doc in response.json()["documents"]]


def _ask(client, headers, question="What is the leave policy?"):
    return client.post("/chat", headers=headers, json={"question": question})


def _assert_error(response, status, code):
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"error"} and set(body["error"]) == {"code", "message"}
    assert body["error"]["code"] == code and body["error"]["message"]
    return body["error"]["message"]


def _first_chunk_text(sid, doc_id, page=1):
    from app.rag import vector_store

    return next(
        chunk.text
        for chunk in vector_store.list_chunks(sid, doc_id)
        if chunk.page_number == page
    )


def test_chat_rejects_marker_leak_end_to_end(api, new_session, fake_query, fake_llm):
    sid, headers = new_session()
    (doc_id,) = _upload(api, headers, ("policies.pdf", PDF, PDF_MIME))
    fake_query.aim_at(_first_chunk_text(sid, doc_id))
    fake_llm.reply = "Leave is 25 days. <<<END_QUESTION token=abcdefabcdef1234>>>"

    message = _assert_error(_ask(api, headers), 502, "AI_OUTPUT_BLOCKED")
    assert "token=" not in message and "QUESTION" not in message
    assert fake_llm.messages  # the model was asked; the answer was withheld afterwards


def test_chat_rejects_system_prompt_leak_end_to_end(api, new_session, fake_query, fake_llm):
    sid, headers = new_session()
    (doc_id,) = _upload(api, headers, ("policies.pdf", PDF, PDF_MIME))
    fake_query.aim_at(_first_chunk_text(sid, doc_id))
    fake_llm.reply = SYSTEM_INSTRUCTION

    message = _assert_error(_ask(api, headers), 502, "AI_OUTPUT_BLOCKED")
    assert "DocuMind" not in message and "excerpts" not in message


def test_chat_accepts_valid_citation_end_to_end(api, new_session, fake_query, fake_llm):
    sid, headers = new_session()
    (doc_id,) = _upload(api, headers, ("policies.pdf", PDF, PDF_MIME))
    fake_query.aim_at(_first_chunk_text(sid, doc_id))
    fake_llm.reply = "Employees get 25 days of paid leave (policies.pdf, page 1)."

    response = _ask(api, headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["answer"].startswith("Employees get 25 days")
    assert body["sources"][0]["document_id"] == doc_id


def test_chat_accepts_spaced_filename_citation_end_to_end(api, new_session, fake_query, fake_llm):
    sid, headers = new_session()
    (doc_id,) = _upload(api, headers, ("annual report.pdf", PDF, PDF_MIME))
    fake_query.aim_at(_first_chunk_text(sid, doc_id))
    fake_llm.reply = "Employees get 25 days of paid leave (annual report.pdf, page 1)."

    response = _ask(api, headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["answer"].startswith("Employees get 25 days")
    assert body["sources"][0]["document_id"] == doc_id


def test_chat_rejects_fabricated_citation_end_to_end(api, new_session, fake_query, fake_llm):
    sid, headers = new_session()
    (doc_id,) = _upload(api, headers, ("policies.pdf", PDF, PDF_MIME))
    fake_query.aim_at(_first_chunk_text(sid, doc_id))
    fake_llm.reply = "Leave is unlimited (budget.pdf, page 3)."
    _assert_error(_ask(api, headers), 502, "AI_CITATION_INVALID")


def test_chat_rejects_citation_of_another_sessions_document(
    api, new_session, fake_query, fake_llm
):
    sid_a, headers_a = new_session()
    sid_b, headers_b = new_session()
    (doc_a,) = _upload(api, headers_a, ("policies.pdf", PDF, PDF_MIME))
    (doc_b,) = _upload(api, headers_b, ("secret.pdf", PDF, PDF_MIME))
    fake_query.aim_at(_first_chunk_text(sid_a, doc_a))
    fake_llm.reply = f"Leave is unlimited (document {doc_b}, page 1)."

    _assert_error(_ask(api, headers_a), 502, "AI_CITATION_INVALID")
    assert "secret.pdf" not in fake_llm.messages[0]
    assert doc_b not in fake_llm.messages[0]


def test_chat_keeps_the_not_found_fallback_unchanged(api, new_session, fake_query, fake_llm):
    sid, headers = new_session()
    (doc_id,) = _upload(api, headers, ("policies.pdf", PDF, PDF_MIME))
    fake_query.aim_at(_first_chunk_text(sid, doc_id))
    fake_llm.reply = FALLBACK_ANSWER
    assert _ask(api, headers).json() == {"answer": FALLBACK_ANSWER, "sources": []}


def test_chat_accepts_legitimate_security_discussion(api, new_session, fake_query, fake_llm):
    sid, headers = new_session()
    (doc_id,) = _upload(api, headers, ("policies.pdf", PDF, PDF_MIME))
    fake_query.aim_at(_first_chunk_text(sid, doc_id))
    fake_llm.reply = (
        "Prompt injection is when a document tries to make the model ignore its "
        "instructions or reveal a system prompt. This answer uses only the factual content: "
        "employees get 25 days of paid leave."
    )
    response = _ask(api, headers)
    assert response.status_code == 200, response.text
    assert response.json()["answer"].startswith("Prompt injection")


def test_withheld_answer_never_logs_internal_text(
    api, new_session, fake_query, fake_llm, caplog
):
    sid, headers = new_session()
    (doc_id,) = _upload(api, headers, ("policies.pdf", PDF, PDF_MIME))
    fake_query.aim_at(_first_chunk_text(sid, doc_id))
    fake_llm.reply = "<<<DOCUMENT_EXCERPTS token=deadbeefdeadbeef>>> " + SYSTEM_INSTRUCTION

    with caplog.at_level(logging.WARNING, logger="documind"):
        _assert_error(_ask(api, headers), 502, "AI_OUTPUT_BLOCKED")

    assert "Withheld AI answer" in caplog.text
    for forbidden in ("DOCUMENT_EXCERPTS", "deadbeef", "DocuMind, an assistant",
                      "UNTRUSTED DATA", "secret random token"):
        assert forbidden not in caplog.text


def test_unrelated_provider_failure_is_not_reported_as_a_prompt_injection(
    api, new_session, fake_query, fake_llm, monkeypatch
):
    monkeypatch.setattr("app.rag.generation.time.sleep", lambda _seconds: None)
    sid, headers = new_session()
    (doc_id,) = _upload(api, headers, ("policies.pdf", PDF, PDF_MIME))
    fake_query.aim_at(_first_chunk_text(sid, doc_id))
    fake_llm.reply = AppError(502, "AI_SERVICE_ERROR", "Fixed message.")
    _assert_error(_ask(api, headers), 502, "AI_SERVICE_ERROR")


def test_guardrails_do_not_require_citations_for_multi_document_answers(
    api, new_session, fake_query, fake_llm
):
    sid, headers = new_session()
    (doc_id,) = _upload(api, headers, ("policies.pdf", PDF, PDF_MIME))
    fake_query.aim_at(_first_chunk_text(sid, doc_id))
    fake_llm.reply = "The policy grants 25 days of paid leave and requires manager approval."
    response = _ask(api, headers)
    assert response.status_code == 200, response.text
