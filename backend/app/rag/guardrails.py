"""Post-generation safeguards for the RAG answer.

The prompt in ``app.rag.generation`` already separates instructions, the user question and
retrieved document text, and wraps each block in a per-request random marker. This module is
the second line of defence: it inspects the *model's answer* before the API returns it.

Three checks, all fail-closed and all narrow (no broad keyword filters that would reject a
legitimate document about security or LLM behaviour):

1. **Marker echo** - the answer contains one of our exact internal boundary markers
   (``<<<DOCUMENT_EXCERPTS`` ...) or the internal excerpt header format. Those never belong in
   a user-facing answer and would leak the prompt structure.
2. **System-prompt leakage** - the answer reproduces a long, exact sentence of the system
   instruction. Fingerprints are derived from the real instruction at call time, so they cannot
   drift; short/generic phrases are never used, so an answer that merely *discusses* system
   prompts is accepted.
3. **Citation validation** - any document name/ID, page or paragraph the answer cites must
   exist in the retrieved, already-authorized chunks. Answers with no citation-like references
   are accepted, and the existing "not found" fallback is always accepted.

Errors never contain the matched text, the marker values, the system instruction or retrieved
content: only a fixed message is returned and only a reason label is logged.
"""
import logging
import re

from app.errors import AppError

logger = logging.getLogger("documind")

# --------------------------------------------------------------------------- policy
# Exact marker names used by generation.build_messages(). Kept here so the detector and the
# prompt builder are checked against each other by a test.
EXCERPT_START_MARKER = "DOCUMENT_EXCERPTS"
EXCERPT_END_MARKER = "END_DOCUMENT_EXCERPTS"
QUESTION_START_MARKER = "QUESTION"
QUESTION_END_MARKER = "END_QUESTION"
MARKER_NAMES = (
    EXCERPT_START_MARKER,
    EXCERPT_END_MARKER,
    QUESTION_START_MARKER,
    QUESTION_END_MARKER,
)

# A sentence of the system instruction must be at least this long to be a fingerprint.
_MIN_FINGERPRINT_CHARS = 40
# A run of this many consecutive words copied from the instruction is also a leak, which catches
# partially quoted sentences while still being far too specific to occur in normal discussion.
_FINGERPRINT_WINDOW_WORDS = 10
_CLAUSE_BREAK = re.compile(r";\s*")

_MARKER_ECHO = re.compile(
    r"<<<\s*(?:END_)?(?:DOCUMENT_EXCERPTS|QUESTION)\b",
    re.IGNORECASE,
)
# "[Excerpt 3] file: a.pdf" is the internal excerpt header, not user-facing text.
_EXCERPT_HEADER = re.compile(r"\[Excerpt \d+\]\s*file:", re.IGNORECASE)

_QUOTE_TRANSLATION = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2013": "-",
        "\u2014": "-",
        "\u00a0": " ",
    }
)
_RULE_PREFIX = re.compile(r"^\d+\.\s*")
_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+|\n+")

_DOC_EXTENSIONS = r"pdf|docx|txt|md|rtf|csv|xlsx?|pptx?"
_BARE_FILENAME = re.compile(
    rf"(?<![\w./\\-])([A-Za-z0-9][\w\-()&'.]*\.(?:{_DOC_EXTENSIONS}))(?![\w])",
    re.IGNORECASE,
)
_QUOTED_FILENAME = re.compile(
    rf"[\"'\u201c\u2018]([^\"'\u201d\u2019\n]{{1,200}}?\.(?:{_DOC_EXTENSIONS}))[\"'\u201d\u2019]",
    re.IGNORECASE,
)
_UUID = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_PAGE_REF = re.compile(
    r"\b(?:page|pages|p\.|pp\.|pg\.)\s*#?\s*"
    r"(\d{1,4}(?:\s*(?:[-\u2013\u2014]|,|and|to)\s*\d{1,4})*)",
    re.IGNORECASE,
)
_PARAGRAPH_REF = re.compile(r"\bparagraphs?\s+(\d{1,4})", re.IGNORECASE)
_SMALL_NUMBER = re.compile(r"\d{1,4}")

_MESSAGES = {
    "marker_echo": (
        "AI_OUTPUT_BLOCKED",
        "The AI answer was withheld because it was not safe to display. "
        "Please try asking the question again.",
    ),
    "prompt_leak": (
        "AI_OUTPUT_BLOCKED",
        "The AI answer was withheld because it was not safe to display. "
        "Please try asking the question again.",
    ),
    "citation_invalid": (
        "AI_CITATION_INVALID",
        "The AI answer was withheld because it cited a source that was not used for this "
        "answer. Please try asking the question again.",
    ),
    "sources_missing": (
        "AI_CITATION_INVALID",
        "The AI answer was withheld because it could not be linked to your documents. "
        "Please try asking the question again.",
    ),
}


def _reject(reason: str) -> None:
    """Log only the reason label, then raise a fixed, non-sensitive error."""
    code, message = _MESSAGES[reason]
    logger.warning("Withheld AI answer (%s)", reason)
    raise AppError(502, code, message, reason=reason) from None


def _normalize(text: str) -> str:
    return " ".join(text.translate(_QUOTE_TRANSLATION).casefold().split())


# --------------------------------------------------------------------------- marker echo
def contains_internal_marker(answer: str) -> bool:
    """True if the answer echoes one of our exact boundary markers or excerpt headers.

    Only the literal internal marker vocabulary counts. Discussing "prompt injection",
    "markers", "system prompts" or "document instructions" in prose does not.
    """
    return bool(_MARKER_ECHO.search(answer) or _EXCERPT_HEADER.search(answer))


# --------------------------------------------------------------------------- prompt leak
def prompt_fingerprints(system_instruction: str, fallback_answer: str) -> list[str]:
    """Long, exact sentences/clauses of the system instruction, normalized and de-numbered.

    The fallback sentence is excluded: it is a legitimate user-facing answer, not a leak.
    Short fragments are excluded so an answer that explains AI safety in general is accepted.
    """
    fallback = _normalize(fallback_answer)
    fingerprints: list[str] = []
    for sentence in _SENTENCE_BREAK.split(system_instruction):
        sentence = _RULE_PREFIX.sub("", _normalize(sentence))
        for piece in [sentence, *_CLAUSE_BREAK.split(sentence)]:
            if len(piece) < _MIN_FINGERPRINT_CHARS:
                continue
            if fallback and fallback in piece:
                continue
            if piece not in fingerprints:
                fingerprints.append(piece)
    return fingerprints


def _fingerprint_windows(fingerprint: str) -> list[str]:
    words = fingerprint.split()
    if len(words) < _FINGERPRINT_WINDOW_WORDS:
        return []
    size = _FINGERPRINT_WINDOW_WORDS
    return [
        " ".join(words[start : start + size])
        for start in range(len(words) - size + 1)
    ]


def leaks_system_prompt(answer: str, system_instruction: str, fallback_answer: str) -> bool:
    """True if the answer reproduces a long exact sentence (or long run of words) of the
    hidden instruction. A partial quote of at least ten consecutive instructions words counts;
    a paraphrase or a general discussion of system prompts does not.
    """
    normalized_answer = _normalize(answer)
    for fingerprint in prompt_fingerprints(system_instruction, fallback_answer):
        if fingerprint in normalized_answer:
            return True
        if any(window in normalized_answer for window in _fingerprint_windows(fingerprint)):
            return True
    return False


# --------------------------------------------------------------------------- citations
def _clean_name(value: str) -> str:
    name = value.strip().strip("\"'").replace("\\", "/")
    return name.rsplit("/", 1)[-1].strip().casefold()


def _chunk_paragraphs(chunk: dict) -> int | None:
    index = chunk.get("paragraph_index")
    return None if index is None else int(index) + 1


# Words that may immediately precede a cited filename in natural prose
# ("based on annual report.pdf", "in annual report.pdf", "the annual report.pdf").
_CITATION_INTRO_WORDS = {"the", "a", "an", "in", "from", "see", "per", "via", "on", "document", "file"}
_CITATION_INTRO_PHRASES = {("based", "on"), ("according", "to")}
_TOKEN_DELIMITERS = set("\"'“”‘’([{<>:;,\n")


def _is_citation_token_start(answer: str, start: int) -> bool:
    """True when a filename match at ``start`` begins a citation token.

    The match must not be the suffix of a longer fabricated filename: scan
    backwards over filename characters and require that what precedes the
    match is a delimiter (quote/paren/boundary), a sentence boundary, or a
    citation-introducer word/phrase -- anything else means the preceding
    words are part of the cited name itself (e.g. "secret annual report.pdf").
    """
    token_start = start
    while token_start > 0:
        ch = answer[token_start - 1]
        if ch in _TOKEN_DELIMITERS:
            break
        if ch == "." and token_start < len(answer) and answer[token_start].isspace():
            break  # sentence/abbreviation boundary just before the match
        if ch.isalnum() or ch in " ._-()&'":
            token_start -= 1
            continue
        break
    prefix_words = answer[token_start:start].casefold().split()
    if not prefix_words:
        return True
    if len(prefix_words) >= 2 and tuple(prefix_words[-2:]) in _CITATION_INTRO_PHRASES:
        return True
    return prefix_words[-1] in _CITATION_INTRO_WORDS


def citation_problems(answer: str, chunks: list[dict]) -> set[str]:
    """Return the set of citation problems found in ``answer`` (empty when it is clean).

    Only references to the *retrieved* context are accepted, so a document name, ID, page or
    paragraph that belongs to another user/session (or does not exist) is rejected. An answer
    with no citation-like references has no problems: citations are never required, only
    validated when present. Complete retrieved filenames (including names with spaces) are
    matched first and masked before unknown-name detection.
    """
    known_names = {str(c["filename"]).strip().casefold() for c in chunks}
    known_ids = {str(c["document_id"]).casefold() for c in chunks}
    problems: set[str] = set()

    # Complete retrieved filenames first (longest first): a filename with
    # spaces must be recognized as a whole, not by its trailing token, which
    # the regexes below cannot capture. Matched spans are masked out so the
    # fallback unknown-name detection never re-reads part of a known name.
    cited_names: set[str] = set()
    claimed: list[tuple[int, int]] = []
    known_originals = sorted(
        {name for name in (str(c["filename"]).strip() for c in chunks) if name},
        key=len,
        reverse=True,
    )
    for known in known_originals:
        for match in re.finditer(re.escape(known), answer, re.IGNORECASE):
            start, end = match.span()
            if start > 0 and (answer[start - 1].isalnum() or answer[start - 1] in "._-"):
                continue
            if end < len(answer) and (answer[end].isalnum() or answer[end] == "_"):
                continue
            if any(start < claimed_end and claimed_start < end for claimed_start, claimed_end in claimed):
                continue
            if not _is_citation_token_start(answer, start):
                continue
            claimed.append((start, end))
            cited_names.add(known.casefold())
    masked = list(answer)
    for start, end in claimed:
        masked[start:end] = [" "] * (end - start)
    search_text = "".join(masked)

    # Fallback detection must apply the same token boundary: a match that is
    # only the trailing token of a longer fabricated name (e.g. "secret
    # report.pdf" for retrieved "report.pdf") is not a valid citation.
    for pattern in (_QUOTED_FILENAME, _BARE_FILENAME):
        for match in pattern.finditer(search_text):
            name = _clean_name(match.group(1))
            if name in known_names and _is_citation_token_start(search_text, match.start(1)):
                cited_names.add(name)
            else:
                problems.add("unknown document name")

    for match in _UUID.finditer(answer):
        if match.group(0).casefold() not in known_ids:
            problems.add("unknown document id")

    # Page/paragraph claims are only checked against the documents the answer talks about when
    # it names them; otherwise every retrieved (and therefore authorized) chunk is in scope.
    scoped = [
        c
        for c in chunks
        if not cited_names or str(c["filename"]).strip().casefold() in cited_names
    ]

    page_numbers: set[int] = set()
    for match in _PAGE_REF.finditer(answer):
        page_numbers.update(int(number) for number in _SMALL_NUMBER.findall(match.group(1)))
    if page_numbers:
        valid_pages = {int(c["page"]) for c in scoped if c.get("page") is not None}
        if not page_numbers.issubset(valid_pages):
            problems.add("invalid page reference")

    # "Paragraph N" is DocuMind's own DOCX provenance format. Only validate it when the scoped
    # context actually has paragraph provenance, so plain prose in a PDF is not rejected.
    paragraph_numbers: set[int] = set()
    for match in _PARAGRAPH_REF.finditer(answer):
        paragraph_numbers.add(int(match.group(1)))
    if paragraph_numbers:
        valid_paragraphs = {
            number
            for number in (_chunk_paragraphs(c) for c in scoped)
            if number is not None
        }
        if valid_paragraphs and not paragraph_numbers.issubset(valid_paragraphs):
            problems.add("invalid paragraph reference")

    return problems


def _source_problems(sources, chunks: list[dict]) -> set[str]:
    """Every returned source must come from the chunks that were actually given to the model."""
    retrieved_ids = {str(c["document_id"]) for c in chunks}
    problems: set[str] = set()
    for source in sources:
        document_id = str(source.document_id)
        if document_id not in retrieved_ids:
            problems.add("source outside retrieved context")
            continue
        pages = {
            c.get("page") for c in chunks if str(c["document_id"]) == document_id
        }
        if source.page not in pages:
            problems.add("source page outside retrieved context")
    return problems


# --------------------------------------------------------------------------- entry point
def validate_answer(
    answer: str,
    chunks: list[dict],
    sources,
    *,
    system_instruction: str,
    fallback_answer: str,
) -> None:
    """Fail closed if the answer leaks internals or cites the wrong context.

    The existing not-found fallback is always accepted (it needs no citation and exposes
    nothing internal). Everything else must pass all three checks.
    """
    if _normalize(answer) == _normalize(fallback_answer):
        return
    if contains_internal_marker(answer):
        _reject("marker_echo")
    if leaks_system_prompt(answer, system_instruction, fallback_answer):
        _reject("prompt_leak")
    if not sources:
        _reject("sources_missing")
    if _source_problems(sources, chunks) or citation_problems(answer, chunks):
        _reject("citation_invalid")
