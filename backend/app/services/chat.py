"""Chat (RAG) pipeline for ONE question: validate -> retrieve -> generate -> build sources.

Everything here is synchronous and blocking (disk, FAISS, network). The route runs it in a
worker thread (asyncio.to_thread) so the server stays responsive, like the Phase 2 routes.

Session isolation: the only index ever opened is the one under the caller's own session
folder, and it is opened through vector_store.load_store, which verifies the signature.
"""
import logging

from app.config import get_settings
from app.errors import AppError
from app.processing.errors import PipelineError
from app.rag import embeddings, generation, vector_store
from app.schemas import ChatResponse, DocumentStatus, SourceOut
from app.services import documents as document_service
from app.services.locks import session_lock
from app.storage.artifacts import ArtifactStore, LocalArtifactStore

logger = logging.getLogger("documind")

SNIPPET_MAX_CHARS = 300  # how much of a chunk is shown as the source snippet


# --------------------------------------------------------------------------- validation
def validate_question(raw: object) -> str:
    """Return the trimmed question or raise INVALID_QUESTION (422)."""
    limit = get_settings().max_question_length
    if not isinstance(raw, str):
        raise AppError(422, "INVALID_QUESTION", 'Send a JSON body like {"question": "your question"}.')
    question = raw.strip()
    if not question:
        raise AppError(422, "INVALID_QUESTION", "The question is empty. Type a question first.")
    if len(question) > limit:
        raise AppError(
            422, "INVALID_QUESTION",
            f"The question is too long ({len(question)} characters). The limit is {limit}.",
        )
    return question


# --------------------------------------------------------------------------- helpers
def make_snippet(text: str, max_chars: int = SNIPPET_MAX_CHARS) -> str:
    """Short, single-line excerpt that ends at a word boundary."""
    flat = " ".join(text.split())
    if len(flat) <= max_chars:
        return flat
    cut = flat[:max_chars].rsplit(" ", 1)[0] or flat[:max_chars]
    return cut.rstrip(" ,;:.") + "…"


def _embedding_failure(exc: PipelineError) -> AppError:
    """Translate an embedding failure into an API error (fixed messages, no details)."""
    if exc.code == "EMBEDDING_RATE_LIMITED":
        return generation.map_gemini_failure(429)
    if exc.code == "EMBEDDING_AUTH_FAILED":
        return generation.map_gemini_failure(401)
    return generation.map_gemini_failure(500)  # service error / bad response -> AI_SERVICE_ERROR


def _ready_documents(
    session_id: str, *, user_id: str | None = None, artifact_store: ArtifactStore | None = None
) -> dict:
    """{document_id: DocumentOut} for documents that are fully processed (status ready)."""
    docs = document_service.list_documents(session_id, user_id=user_id, artifact_store=artifact_store)
    ready = {d.document_id: d for d in docs if d.status == DocumentStatus.READY}
    if ready:
        return ready
    if any(d.status in (DocumentStatus.UPLOADED, DocumentStatus.PROCESSING) for d in docs):
        raise AppError(
            409, "DOCUMENTS_NOT_READY",
            "Your documents are still being processed. Try again in a moment.",
        )
    raise AppError(
        409, "NO_DOCUMENTS",
        "There are no documents to search yet. Upload a PDF or DOCX file first.",
    )


# --------------------------------------------------------------------------- retrieval
def retrieve(
    session_id: str,
    question: str,
    *,
    user_id: str | None = None,
    artifact_store: ArtifactStore | None = None,
) -> list[dict]:
    """Find the chunks most relevant to the question.

    Returns up to TOP_K dicts: document_id, filename, page, chunk_index, text, score (best first).
    Only chunks of documents that are currently 'ready' in this session's registry can be
    returned, so text of a deleted document can never reach Gemini even if it lingered.
    """
    settings = get_settings()
    artifacts = artifact_store or LocalArtifactStore()

    # Read the document list and the index under ONE lock hold, so a delete cannot slip in
    # between and leave us with a list and an index that disagree. (The lock is re-entrant.)
    with session_lock(session_id):
        artifacts.ensure_session(session_id, user_id)
        ready = _ready_documents(session_id, user_id=user_id, artifact_store=artifacts)
        store = vector_store.load_for_search(session_id)  # signature + consistency checks
    if store is None or store.index.ntotal == 0:
        raise AppError(
            409, "NO_DOCUMENTS",
            "There is nothing to search yet. Upload a PDF or DOCX file first.",
        )

    try:
        query_vector = embeddings.embed_query(question)
    except PipelineError as exc:
        logger.warning("Question embedding failed: %s", exc.code)
        raise _embedding_failure(exc) from None

    # Ask for more than TOP_K, then filter: some hits might belong to documents that are not
    # 'ready' any more. (A flat index is exact and fast at this size.)
    hits = vector_store.search(store, query_vector, settings.top_k * 3)
    picked: list[dict] = []
    for chunk, score in hits:
        if chunk.document_id not in ready or score < settings.min_relevance_score:
            continue
        picked.append(
            {
                "document_id": chunk.document_id,
                "filename": ready[chunk.document_id].filename,
                "page": chunk.page_number,  # stays None for DOCX: never invented
                "paragraph_index": chunk.paragraph_index,  # DOCX position; None for PDF
                "section": (
                    f"Paragraph {chunk.paragraph_index + 1}"
                    if chunk.page_number is None and chunk.paragraph_index is not None
                    else None
                ),
                "chunk_index": chunk.chunk_index,
                "text": chunk.text,
                "score": score,
            }
        )
        if len(picked) == settings.top_k:
            break
    return picked


def build_sources(chunks: list[dict]) -> list[SourceOut]:
    """One source per (document, page), best match first. Only chunks given to Gemini.

    DOCX files have no pages (page is None); collapsing all their chunks into one source
    would hide which passage was used, so for them each chunk is its own source.
    """
    seen: set = set()
    sources: list[SourceOut] = []
    for c in chunks:
        key = (c["document_id"], c["page"]) if c["page"] is not None else (c["document_id"], "chunk", c["chunk_index"])
        if key in seen:
            continue
        seen.add(key)
        sources.append(
            SourceOut(
                document_id=c["document_id"],
                document_name=c["filename"],
                page=c["page"],
                section=c.get("section"),
                snippet=make_snippet(c["text"]),
            )
        )
    return sources


# --------------------------------------------------------------------------- main entry
def answer_question(
    session_id: str,
    question: str,
    *,
    user_id: str | None = None,
    artifact_store: ArtifactStore | None = None,
) -> ChatResponse:
    embeddings.ensure_configured()  # 503 right away if GOOGLE_API_KEY is missing
    chunks = retrieve(session_id, question, user_id=user_id, artifact_store=artifact_store)

    if not chunks:
        # Nothing in the documents is close enough to the question. No point (or cost) in
        # asking Gemini: answer with the fixed sentence.
        return ChatResponse(answer=generation.FALLBACK_ANSWER, sources=[])

    answer = generation.generate_answer(question, chunks)
    if generation.is_fallback(answer):
        return ChatResponse(answer=generation.FALLBACK_ANSWER, sources=[])
    return ChatResponse(answer=answer, sources=build_sources(chunks))
