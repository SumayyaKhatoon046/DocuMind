import pytest

from app.processing.chunking import chunk_units
from app.processing.extraction import TextUnit
from tests.helpers import LOREM


def _pdf_units(*pages):
    return [TextUnit(text=t, page_number=i, paragraph_index=None) for i, t in enumerate(pages, 1)]


def test_chunks_respect_size_and_carry_metadata():
    units = _pdf_units(LOREM * 12, LOREM * 3)
    chunks = chunk_units(units, "doc-1", "report.pdf", 1000, 200)
    assert len(chunks) > 2
    for i, c in enumerate(chunks):
        assert c.document_id == "doc-1" and c.filename == "report.pdf"
        assert c.chunk_index == i
        assert 0 < len(c.text) <= 1000
        assert c.char_count == len(c.text)
        assert c.page_number in (1, 2)
        assert c.paragraph_index is None


def test_chunks_never_cross_pages():
    chunks = chunk_units(_pdf_units("Alpha text here.", "Beta text here."), "d", "f.pdf", 1000, 200)
    assert [c.page_number for c in chunks] == [1, 2]
    assert "Beta" not in chunks[0].text


def test_overlap_repeats_end_of_previous_chunk():
    chunks = chunk_units(_pdf_units(LOREM * 12), "d", "f.pdf", 1000, 200)
    assert len(chunks) >= 2
    for prev, nxt in zip(chunks, chunks[1:]):
        # The start of the next chunk must appear at the end of the previous one.
        head = nxt.text[:40]
        assert head in prev.text[-260:], (head, prev.text[-260:])


def test_zero_overlap_has_no_repeated_text():
    chunks = chunk_units(_pdf_units(LOREM * 12), "d", "f.pdf", 1000, 0)
    for prev, nxt in zip(chunks, chunks[1:]):
        assert nxt.text[:40] not in prev.text[-100:]


def test_docx_chunks_have_null_page_and_paragraph_index():
    units = [TextUnit(text=f"Paragraph number {i}. " * 20, page_number=None, paragraph_index=i) for i in range(6)]
    chunks = chunk_units(units, "d", "f.docx", 1000, 200)
    assert all(c.page_number is None for c in chunks)
    assert chunks[0].paragraph_index == 0
    assert [c.paragraph_index for c in chunks] == sorted(c.paragraph_index for c in chunks)


def test_paragraph_boundaries_preferred():
    text = ("First paragraph. " * 20).strip() + "\n\n" + ("Second paragraph. " * 20).strip()
    chunks = chunk_units(_pdf_units(text), "d", "f.pdf", 400, 0)
    assert chunks[0].text.endswith("First paragraph.")
    assert chunks[1].text.startswith("Second paragraph.")


def test_giant_word_is_hard_split():
    chunks = chunk_units(_pdf_units("x" * 2500), "d", "f.pdf", 1000, 100)
    assert all(len(c.text) <= 1000 for c in chunks)
    assert sum(len(c.text) for c in chunks) >= 2500


def test_empty_input_gives_no_chunks():
    assert chunk_units([], "d", "f.pdf") == []


@pytest.mark.parametrize("size,overlap", [(100, 100), (100, 150), (0, 0)])
def test_invalid_settings_rejected(size, overlap):
    with pytest.raises(ValueError):
        chunk_units(_pdf_units("hello"), "d", "f.pdf", size, overlap)
