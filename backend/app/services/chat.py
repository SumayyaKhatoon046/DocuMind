"""Chat (RAG) pipeline for ONE question: validate -> retrieve -> generate -> build sources.

Everything here is synchronous and blocking (disk, FAISS, network). The route runs it in a
worker thread (asyncio.to_thread) so the server stays responsive, like the Phase 2 routes.

Session isolation: the only index ever opened is the one under the caller's own session
folder, and it is opened through vector_store.load_store, which verifies the signature.

Output safety: retrieved text is untrusted data, so the model's answer is checked by
app.rag.guardrails (internal-marker/prompt leakage, citations outside the retrieved context)
before it is returned. A rejected answer becomes a fixed, non-sensitive AI error.
"""
import logging
from contextlib import ExitStack

from app.config import get_settings
from app.errors import AppError
from app.processing.errors import PipelineError
from app.rag import embeddings, generation, guardrails, vector_store
from app.schemas import ChatResponse, DocumentOut, DocumentStatus, SourceOut
from app.services import documents as document_service
from app.services.locks import scope_activity
from app.security.audit import audit_event
from app.services.paths import registry_path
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


def _search_unavailable() -> AppError:
    """Non-sensitive fail-closed answer for a required index that cannot be read."""
    return AppError(
        503,
        "SEARCH_UNAVAILABLE",
        "Document search is temporarily unavailable. Please try again later.",
    )


# Errors that mean a required, owned registry/index cannot be trusted. They are folded
# into the single non-sensitive SEARCH_UNAVAILABLE response. Anything else (auth,
# authorization, provider failures, programming errors) propagates unchanged.
_INDEX_FAILURE_CODES = frozenset(
    {"INDEX_INTEGRITY_FAILED", "EMBEDDING_DIMENSION_MISMATCH"}
)


def _is_index_failure(exc: AppError) -> bool:
    return exc.code in _INDEX_FAILURE_CODES


def _index_failure(exc: AppError, user_id: str | None, session_id: str) -> AppError:
    """Audit one index-integrity failure at the service layer, then fail closed."""
    reason = (
        "dimension_mismatch"
        if exc.code == "EMBEDDING_DIMENSION_MISMATCH"
        else "integrity_failed"
    )
    audit_event(
        "artifact_integrity_failure",
        "failure",
        actor_id=user_id,
        session_id=session_id,
        reason=reason,
    )
    return _search_unavailable()


async def owned_sessions(
    session_id: str, user_id: str | None, repository
) -> dict[str, set[str] | None]:
    """Sessions searchable by this caller, mapped to the document IDs they may expose.

    Anonymous callers keep the original single-session behaviour: the session itself is the
    identity. A signed-in caller is scoped to every login session they own, so documents
    uploaded before a re-login stay searchable from the new session.
    """
    if user_id is None or repository is None:
        return {session_id: None}
    records = await repository.list_for_user(user_id)
    grouped: dict[str, set[str]] = {}
    for record in records:
        grouped.setdefault(record.session_id, set()).add(record.document_id)
    return grouped


def _load_ready(
    scope: dict[str, set[str] | None],
    *,
    user_id: str | None,
    artifact_store: ArtifactStore,
    expired_sink: list[tuple[str, DocumentOut]] | None = None,
) -> tuple[dict[str, tuple[str, DocumentOut]], list[DocumentOut]]:
    """Load the registry for every scoped session and split ready documents from the rest.

    For an owner-scoped request, every session the database says holds a document must still
    have a readable registry containing that document. A missing or incomplete registry fails
    closed: returning a partial answer would silently hide documents the caller owns.
    """
    ready: dict[str, tuple[str, DocumentOut]] = {}
    everything: list[DocumentOut] = []
    for sid in sorted(scope):
        expected = scope[sid]
        # Collect restart-interrupted expiries per session so the async caller can sync
        # them to the document repository after this thread finishes (Task 5).
        session_expired: list[DocumentOut] = []
        try:
            docs = document_service.list_documents(
                sid,
                user_id=user_id,
                artifact_store=artifact_store,
                expired_sink=session_expired if expired_sink is not None else None,
            )
            if expired_sink is not None:
                expired_sink.extend((sid, doc) for doc in session_expired)
        except AppError as exc:
            if _is_index_failure(exc):
                raise _search_unavailable() from exc
            raise
        if expected is not None:
            if not registry_path(sid).exists():
                raise _search_unavailable()
            loaded_ids = {doc.document_id for doc in docs}
            if not expected.issubset(loaded_ids):
                raise _search_unavailable()
        for doc in docs:
            if expected is not None and doc.document_id not in expected:
                continue
            everything.append(doc)
            if doc.status == DocumentStatus.READY:
                ready[doc.document_id] = (sid, doc)
    return ready, everything


# --------------------------------------------------------------------------- retrieval
def retrieve(
    session_id: str,
    question: str,
    *,
    user_id: str | None = None,
    artifact_store: ArtifactStore | None = None,
    scope: dict[str, set[str] | None] | None = None,
    expired_sink: list[tuple[str, DocumentOut]] | None = None,
) -> list[dict]:
    """Find the chunks most relevant to the question.

    Returns up to TOP_K dicts: document_id, filename, page, chunk_index, text, score (best first).
    Only chunks of documents that are currently 'ready' in the caller's registries can be
    returned, so text of a deleted document can never reach Gemini even if it lingered. With
    an owner scope, chunks from every session the caller owns are searched together.
    """
    settings = get_settings()
    artifacts = artifact_store or LocalArtifactStore()
    scope_map = {session_id: None} if scope is None else scope

    with ExitStack() as leases:
        # Hold a shared lease on every contributing session for the whole retrieval. A
        # deletion that starts after this point waits, so the registries and indexes cannot
        # be swapped underneath the search (the F1 invariant).
        for sid in sorted(scope_map):
            leases.enter_context(scope_activity(sid))

        ready, everything = _load_ready(
            scope_map, user_id=user_id, artifact_store=artifacts, expired_sink=expired_sink
        )
        if not ready:
            if any(
                doc.status in (DocumentStatus.UPLOADED, DocumentStatus.PROCESSING)
                for doc in everything
            ):
                raise AppError(
                    409,
                    "DOCUMENTS_NOT_READY",
                    "Your documents are still being processed. Try again in a moment.",
                )
            raise AppError(
                409,
                "NO_DOCUMENTS",
                "There are no documents to search yet. Upload a PDF or DOCX file first.",
            )

        # One verified index per session that holds a ready document. A ready document whose
        # signed index is missing (or empty) means search cannot be complete: fail closed.
        stores = {}
        for _document_id, (sid, _doc) in ready.items():
            if sid in stores:
                continue
            try:
                store = vector_store.load_for_search(sid)  # signature + consistency checks
            except AppError as exc:
                if _is_index_failure(exc):
                    raise _index_failure(exc, user_id, sid) from exc
                raise
            if store is None or store.index.ntotal == 0:
                raise _search_unavailable()
            stores[sid] = store

        try:
            query_vector = embeddings.embed_query(question)
        except PipelineError as exc:
            logger.warning("Question embedding failed: %s", exc.code)
            raise _embedding_failure(exc) from None

        # Ask for more than TOP_K per session, then merge: some hits might belong to
        # documents that are not 'ready' any more, and several sessions contribute.
        candidates: list[tuple] = []
        for store in stores.values():
            try:
                candidates.extend(
                    vector_store.search(store, query_vector, settings.top_k * 3)
                )
            except AppError as exc:
                if _is_index_failure(exc):
                    raise _index_failure(exc, user_id, session_id) from exc
                raise
        candidates = [
            (chunk, score)
            for chunk, score in candidates
            if chunk.document_id in ready and score >= settings.min_relevance_score
        ]
        candidates.sort(key=lambda pair: pair[1], reverse=True)

        picked: list[dict] = []
        for chunk, score in candidates:
            _sid, doc = ready[chunk.document_id]
            picked.append(
                {
                    "document_id": chunk.document_id,
                    "filename": doc.filename,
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
    scope: dict[str, set[str] | None] | None = None,
    expired_sink: list[tuple[str, DocumentOut]] | None = None,
) -> ChatResponse:
    scope_map = {session_id: None} if scope is None else scope
    with ExitStack() as leases:
        # ONE lease per contributing session covers retrieval, the question embedding, the
        # Gemini call and source building. That is the F1 fix: a delete cannot remove a
        # document after retrieval but before the answer is generated.
        for sid in sorted(scope_map):
            leases.enter_context(scope_activity(sid))
        embeddings.ensure_configured()  # 503 right away if GOOGLE_API_KEY is missing
        chunks = retrieve(
            session_id,
            question,
            user_id=user_id,
            artifact_store=artifact_store,
            scope=scope_map,
            expired_sink=expired_sink,
        )

        if not chunks:
            # Nothing in the documents is close enough to the question. No point (or cost) in
            # asking Gemini: answer with the fixed sentence.
            return ChatResponse(answer=generation.FALLBACK_ANSWER, sources=[])

        answer = generation.generate_answer(question, chunks)
        if generation.is_fallback(answer):
            return ChatResponse(answer=generation.FALLBACK_ANSWER, sources=[])
        sources = build_sources(chunks)
        # Trust boundary: the answer is model output built from untrusted document text. It is
        # checked for internal-marker/prompt leakage and for citations that do not belong to
        # the retrieved (already authorized) chunks before it is returned or rendered.
        try:
            guardrails.validate_answer(
                answer,
                chunks,
                sources,
                system_instruction=generation.SYSTEM_INSTRUCTION,
                fallback_answer=generation.FALLBACK_ANSWER,
            )
        except AppError as exc:
            audit_event(
                "ai_answer_withheld",
                "blocked",
                actor_id=user_id,
                session_id=session_id,
                reason=exc.reason or "output_blocked",
            )
            raise
        return ChatResponse(answer=answer, sources=sources)
