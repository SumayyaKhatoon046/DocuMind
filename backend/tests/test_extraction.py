import pytest

from app.processing.errors import PipelineError
from app.processing.extraction import extract_docx, extract_pdf
from tests.helpers import LOREM, make_docx, make_pdf


def test_helper_builds_a_readable_pdf(tmp_path):
    f = tmp_path / "a.pdf"
    f.write_bytes(make_pdf([LOREM, "Second page text " * 10]))
    units = extract_pdf(f, max_pages=50, max_chars=100_000)
    assert [u.page_number for u in units] == [1, 2]
    assert "Retrieval augmented generation" in units[0].text
    assert "Second page text" in units[1].text
    assert all(u.paragraph_index is None for u in units)


def test_scanned_pdf_is_refused_with_clear_code(tmp_path):
    f = tmp_path / "scan.pdf"
    f.write_bytes(make_pdf(["", "", ""]))  # pages with no selectable text
    with pytest.raises(PipelineError) as e:
        extract_pdf(f, 50, 100_000)
    assert e.value.code == "OCR_NOT_SUPPORTED"
    assert "OCR is not supported" in e.value.message


def test_corrupt_pdf_is_reported(tmp_path):
    f = tmp_path / "bad.pdf"
    f.write_bytes(b"%PDF-1.4\nthis is not really a pdf")
    with pytest.raises(PipelineError) as e:
        extract_pdf(f, 50, 100_000)
    assert e.value.code == "CORRUPT_FILE"


def test_pdf_page_limit(tmp_path):
    f = tmp_path / "long.pdf"
    f.write_bytes(make_pdf([LOREM] * 3))
    with pytest.raises(PipelineError) as e:
        extract_pdf(f, max_pages=2, max_chars=100_000)
    assert e.value.code == "TOO_MANY_PAGES"


def test_pdf_text_cap(tmp_path):
    f = tmp_path / "big.pdf"
    f.write_bytes(make_pdf([LOREM * 5]))
    with pytest.raises(PipelineError) as e:
        extract_pdf(f, 50, max_chars=100)
    assert e.value.code == "DOCUMENT_TOO_LARGE"


def test_docx_paragraphs_and_table_in_order_without_pages(tmp_path):
    f = tmp_path / "a.docx"
    f.write_bytes(make_docx(["Intro paragraph.", "", "Second paragraph."], [["Name", "Age"], ["Asha", "30"]]))
    units = extract_docx(f, max_chars=100_000)
    texts = [u.text for u in units]
    assert texts[0] == "Intro paragraph." and texts[1] == "Second paragraph."
    assert "Name | Age" in texts and "Asha | 30" in texts
    assert all(u.page_number is None for u in units)
    assert [u.paragraph_index for u in units] == list(range(len(units)))  # empty paragraph skipped


def test_docx_without_text(tmp_path):
    f = tmp_path / "empty.docx"
    f.write_bytes(make_docx(["", "  "]))
    with pytest.raises(PipelineError) as e:
        extract_docx(f, 100_000)
    assert e.value.code == "NO_TEXT_FOUND"
