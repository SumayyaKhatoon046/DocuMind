"""Pull text out of PDF and DOCX files.

Position information (used later for citations):
  * PDF  -> real page numbers (1-based). One TextUnit per page.
  * DOCX -> Word files have NO fixed pages (pages only exist once a printer lays the text
            out), so we cannot know them. Instead each paragraph/table row gets a
            `paragraph_index` (its order in the document, starting at 0) and
            `page_number` is None. This is a known limitation.

This module does not need FastAPI or the settings: limits are passed in, which keeps it
easy to test.
"""
import logging
from dataclasses import dataclass
from pathlib import Path

from app.processing.cleaning import clean_text
from app.processing.errors import PipelineError

logger = logging.getLogger("documind")

# A real text PDF has hundreds of characters per page. Below this average we assume the
# pages are pictures (a scan) and refuse, because we have no OCR.
MIN_CHARS_PER_PAGE = 25


@dataclass(frozen=True)
class TextUnit:
    text: str
    page_number: int | None  # PDF page (1-based); None for DOCX
    paragraph_index: int | None  # DOCX position; None for PDF


def extract_pdf(path: Path, max_pages: int, max_chars: int) -> list[TextUnit]:
    from pypdf import PdfReader  # imported here so unrelated tests don't need it

    try:
        reader = PdfReader(str(path))
        if reader.is_encrypted:
            raise PipelineError("PDF_ENCRYPTED", "Password-protected PDFs are not supported.")
        page_count = len(reader.pages)
        if page_count == 0:
            raise PipelineError("CORRUPT_FILE", "This PDF has no pages.")
        if page_count > max_pages:
            raise PipelineError(
                "TOO_MANY_PAGES", f"This PDF has {page_count} pages. The limit is {max_pages}."
            )
        units: list[TextUnit] = []
        total = 0
        for number, page in enumerate(reader.pages, start=1):
            text = clean_text(page.extract_text() or "")
            total += len(text)
            if total > max_chars:
                raise PipelineError(
                    "DOCUMENT_TOO_LARGE", "This document contains too much text to process."
                )
            if text:
                units.append(TextUnit(text=text, page_number=number, paragraph_index=None))
    except PipelineError:
        raise
    except Exception:  # pypdf raises many different error types on damaged files
        logger.warning("PDF extraction failed", exc_info=True)
        raise PipelineError("CORRUPT_FILE", "This PDF could not be read. It may be damaged.")

    if total < MIN_CHARS_PER_PAGE * page_count:
        raise PipelineError(
            "OCR_NOT_SUPPORTED",
            "This PDF looks like a scan (images of pages) with almost no selectable text. "
            "OCR is not supported. Please upload a PDF that contains real text.",
        )
    return units


def extract_docx(path: Path, max_chars: int) -> list[TextUnit]:
    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    try:
        doc = Document(str(path))
        units: list[TextUnit] = []
        total = 0
        index = 0
        # Walk the body in order so tables stay where they are in the document.
        for child in doc.element.body.iterchildren():
            tag = child.tag.rsplit("}", 1)[-1]
            if tag == "p":
                texts = [Paragraph(child, doc).text]
            elif tag == "tbl":
                texts = []
                for row in Table(child, doc).rows:
                    # Merged cells are repeated by python-docx `row.cells`; emit each once.
                    cells = []
                    seen_tc: set[int] = set()
                    for cell in row.cells:
                        key = id(cell._tc)
                        if key in seen_tc:
                            continue
                        seen_tc.add(key)
                        cell_text = cell.text.strip()
                        if cell_text:
                            cells.append(cell_text)
                    texts.append(" | ".join(cells))
            else:
                continue
            for raw in texts:
                text = clean_text(raw)
                if not text:
                    continue
                total += len(text)
                if total > max_chars:
                    raise PipelineError(
                        "DOCUMENT_TOO_LARGE", "This document contains too much text to process."
                    )
                units.append(TextUnit(text=text, page_number=None, paragraph_index=index))
                index += 1
    except PipelineError:
        raise
    except Exception:
        logger.warning("DOCX extraction failed", exc_info=True)
        raise PipelineError("CORRUPT_FILE", "This Word file could not be read. It may be damaged.")

    if not units:
        raise PipelineError("NO_TEXT_FOUND", "No readable text was found in this document.")
    return units


def extract(kind: str, path: Path, max_pages: int, max_chars: int) -> list[TextUnit]:
    if kind == "pdf":
        return extract_pdf(path, max_pages, max_chars)
    if kind == "docx":
        return extract_docx(path, max_chars)
    raise PipelineError("UNSUPPORTED_FILE_TYPE", "Only PDF and DOCX files are supported.")
