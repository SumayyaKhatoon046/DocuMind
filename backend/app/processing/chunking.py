"""Split extracted text into overlapping chunks.

Strategy ("split on natural boundaries first"):
  1. Cut each unit into paragraphs (blank lines).
  2. A paragraph that is longer than chunk_size is cut into sentences.
  3. A sentence that is still too long is cut by words (last resort: raw characters).
  4. Small pieces are packed together until the next one would not fit in chunk_size.
  5. Each new chunk starts with the last ~chunk_overlap characters of the previous one
     (starting at a word boundary), so an idea that crosses a boundary appears in both.

PDF chunks never cross a page boundary, so `page_number` is always exact.
DOCX chunks may span several paragraphs; `paragraph_index` is the first NEW paragraph
(the overlap text at the start may belong to the paragraph before it).
"""
import re
from itertools import groupby

from app.processing.extraction import TextUnit
from app.schemas import Chunk

# A "piece" is (separator_to_put_before_it, text).
Piece = tuple[str, str]

_PARAGRAPH_SPLIT = re.compile(r"\n\s*\n")
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")
_PARA_SEP = "\n\n"
_INNER_SEP = " "


def _hard_split(text: str, size: int) -> list[str]:
    """Cut text that has no sentence ends: by words, and by raw characters if needed."""
    parts: list[str] = []
    current = ""
    for word in text.split():
        while len(word) > size:  # one giant "word" (e.g. a long URL or base64 blob)
            if current:
                parts.append(current)
                current = ""
            parts.append(word[:size])
            word = word[size:]
        candidate = f"{current} {word}" if current else word
        if len(candidate) <= size:
            current = candidate
        else:
            parts.append(current)
            current = word
    if current:
        parts.append(current)
    return parts


def _pieces_for_unit(text: str, size: int) -> list[Piece]:
    pieces: list[Piece] = []
    for paragraph in _PARAGRAPH_SPLIT.split(text):
        # Single line breaks inside a paragraph are usually just line wrapping (PDFs).
        paragraph = " ".join(paragraph.split())
        if not paragraph:
            continue
        if len(paragraph) <= size:
            pieces.append((_PARA_SEP, paragraph))
            continue
        first = True
        for sentence in _SENTENCE_SPLIT.split(paragraph):
            sub = [sentence] if len(sentence) <= size else _hard_split(sentence, size)
            for part in sub:
                pieces.append((_PARA_SEP if first else _INNER_SEP, part))
                first = False
    return pieces


def _tail(text: str, limit: int) -> str:
    """The last <= limit characters of text, starting at a word boundary."""
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    cut = text[-limit:]
    if not text[-limit - 1].isspace():  # we cut in the middle of a word: drop that part
        match = re.search(r"\s", cut)
        if not match:
            return ""
        cut = cut[match.end():]
    return cut.strip()


def _pack(pieces: list[tuple[str, str, int | None]], size: int, overlap: int):
    """Yield (text, paragraph_index_of_first_new_piece) for each chunk."""
    current = ""
    has_new = False  # does `current` hold anything besides overlap text?
    first_para: int | None = None
    for sep, text, para in pieces:
        candidate = f"{current}{sep}{text}" if current else text
        if len(candidate) <= size:
            if not has_new:
                first_para = para
            current, has_new = candidate, True
            continue
        if has_new:
            yield current, first_para
            # Overlap must leave room for the new piece, so the chunk never exceeds `size`.
            tail = _tail(current, min(overlap, size - len(text) - len(sep)))
        else:
            tail = ""
        current = f"{tail}{sep}{text}" if tail else text
        has_new, first_para = True, para
    if has_new and current:
        yield current, first_para


def chunk_units(
    units: list[TextUnit],
    document_id: str,
    filename: str,
    chunk_size: int = 1000,
    chunk_overlap: int = 200,
) -> list[Chunk]:
    if chunk_size < 1 or not 0 <= chunk_overlap < chunk_size:
        raise ValueError("chunk_overlap must be >= 0 and smaller than chunk_size")

    chunks: list[Chunk] = []
    # Group by page so PDF chunks stay on one page. DOCX units all share page None.
    for page, group in groupby(units, key=lambda u: u.page_number):
        pieces = [
            (sep, text, unit.paragraph_index)
            for unit in group
            for sep, text in _pieces_for_unit(unit.text, chunk_size)
        ]
        for text, para in _pack(pieces, chunk_size, chunk_overlap):
            chunks.append(
                Chunk(
                    document_id=document_id,
                    filename=filename,
                    page_number=page,
                    chunk_index=len(chunks),
                    paragraph_index=para,
                    char_count=len(text),
                    text=text,
                )
            )
    return chunks
