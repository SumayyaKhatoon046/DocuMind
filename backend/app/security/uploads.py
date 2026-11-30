"""Upload safety checks. The rule: never trust anything the client tells us.

The client chooses the file name and the Content-Type, and both can lie. So a file is
accepted only if ALL of these agree:
  1. the extension is allowed,
  2. the declared MIME type matches that extension,
  3. the first bytes of the file really are a PDF / ZIP (magic bytes),
  4. the file actually opens as a PDF / Word document,
  5. (DOCX) the ZIP is not a decompression bomb.
"""
import logging
import re
import unicodedata
import zipfile
from pathlib import Path

from fastapi import UploadFile

from app.errors import AppError

logger = logging.getLogger("documind")

# extension -> (kind, allowed MIME types, magic bytes the file must start with)
ALLOWED_TYPES = {
    ".pdf": ("pdf", {"application/pdf"}, b"%PDF"),
    ".docx": (
        "docx",
        {"application/vnd.openxmlformats-officedocument.wordprocessingml.document"},
        b"PK\x03\x04",  # DOCX is a ZIP file, and ZIP files start with "PK\x03\x04"
    ),
}
_MAGIC_BY_KIND = {kind: magic for kind, _, magic in ALLOWED_TYPES.values()}
_CHUNK = 64 * 1024  # read uploads in 64 KB pieces so memory use stays small
_UNSAFE = re.compile(r"[^\w.\- ()]")


def sanitize_filename(raw: str | None) -> str:
    """Make a safe DISPLAY name. It is never used to build a path on disk."""
    name = (raw or "").replace("\\", "/").split("/")[-1]  # drop any folder parts (../../x)
    name = unicodedata.normalize("NFKC", name)
    name = _UNSAFE.sub("_", name).strip(" .")
    if len(name) > 100:
        stem, dot, ext = name.rpartition(".")
        name = (stem[: 100 - len(ext) - 1] + dot + ext) if dot else name[:100]
    return name or "document"


def validate_declared_type(filename: str | None, content_type: str | None) -> str:
    """Check extension + MIME type. Returns 'pdf' or 'docx'."""
    ext = Path(sanitize_filename(filename)).suffix.lower()
    if ext not in ALLOWED_TYPES:
        raise AppError(415, "UNSUPPORTED_FILE_TYPE", "Only .pdf and .docx files are supported.")
    kind, mimes, _ = ALLOWED_TYPES[ext]
    declared = (content_type or "").split(";")[0].strip().lower()
    if declared not in mimes:
        raise AppError(
            415,
            "UNSUPPORTED_FILE_TYPE",
            f"The file's content type does not match a {ext} file.",
        )
    return kind


def check_magic_bytes(kind: str, head: bytes) -> None:
    if not head.startswith(_MAGIC_BY_KIND[kind]):
        raise AppError(
            415,
            "FILE_CONTENT_MISMATCH",
            f"The file's contents are not a real {kind.upper()} file (the name or type was wrong).",
        )


async def stream_to_disk(upload: UploadFile, dest: Path, kind: str, max_bytes: int) -> int:
    """Copy an upload to `dest` in small pieces, enforcing the size limit WHILE reading.

    Returns the size in bytes. On any problem the partial file is deleted.
    """
    size = 0
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        with open(dest, "wb") as out:
            while True:
                piece = await upload.read(_CHUNK)
                if not piece:
                    break
                if size == 0:
                    check_magic_bytes(kind, piece)  # fail on the very first bytes
                size += len(piece)
                if size > max_bytes:
                    raise AppError(
                        413,
                        "FILE_TOO_LARGE",
                        f"The file is larger than the {max_bytes / (1024 * 1024):g} MB limit.",
                    )
                out.write(piece)
        if size == 0:
            raise AppError(400, "EMPTY_FILE", "The file is empty.")
        return size
    except BaseException:
        dest.unlink(missing_ok=True)
        raise


def check_docx_zip(
    path: Path, max_entries: int, max_uncompressed_bytes: int, max_ratio: int
) -> None:
    """Reject ZIP bombs and files that are not Word documents, WITHOUT unpacking anything.

    A bomb is a tiny ZIP that expands to gigabytes. The ZIP directory tells us each entry's
    compressed and uncompressed size, so we can refuse before reading any content.
    """
    try:
        with zipfile.ZipFile(path) as zf:
            infos = zf.infolist()
            if len(infos) > max_entries:
                raise AppError(422, "ZIP_BOMB_SUSPECTED", "This file has too many internal parts.")
            total = 0
            for info in infos:
                if info.flag_bits & 0x1:
                    raise AppError(422, "CORRUPT_FILE", "Encrypted Word files are not supported.")
                total += info.file_size
                if total > max_uncompressed_bytes:
                    raise AppError(
                        422, "ZIP_BOMB_SUSPECTED", "This file expands to an unsafe size."
                    )
                # A forged header can claim 0 compressed bytes for a real entry. The ratio
                # check below would silently skip it, so refuse the impossible header here.
                if info.compress_size == 0 and info.file_size > 0:
                    raise AppError(
                        422, "ZIP_BOMB_SUSPECTED", "This Word file has an invalid compressed size."
                    )
                if info.compress_size and info.file_size / info.compress_size > max_ratio:
                    raise AppError(
                        422, "ZIP_BOMB_SUSPECTED", "This file is compressed suspiciously tightly."
                    )
            names = {i.filename for i in infos}
            if "[Content_Types].xml" not in names or "word/document.xml" not in names:
                raise AppError(422, "CORRUPT_FILE", "This is not a valid Word (.docx) document.")
    except zipfile.BadZipFile:
        raise AppError(422, "CORRUPT_FILE", "This Word file is damaged and cannot be opened.")


def check_structure(
    kind: str,
    path: Path,
    *,
    max_pdf_pages: int,
    docx_max_entries: int,
    docx_max_uncompressed_bytes: int,
    docx_max_ratio: int,
) -> int | None:
    """Cheap 'does this really open?' check done during the upload request.

    Returns the PDF page count (None for DOCX). The slow work (text extraction,
    embeddings) happens later in the background.
    """
    if kind == "docx":
        check_docx_zip(path, docx_max_entries, docx_max_uncompressed_bytes, docx_max_ratio)
        try:
            from docx import Document

            Document(str(path))
        except Exception:
            logger.warning("DOCX open failed", exc_info=True)
            raise AppError(422, "CORRUPT_FILE", "This Word file is damaged and cannot be opened.")
        return None

    from pypdf import PdfReader

    try:
        reader = PdfReader(str(path))
        if reader.is_encrypted:
            raise AppError(422, "PDF_ENCRYPTED", "Password-protected PDFs are not supported.")
        pages = len(reader.pages)
    except AppError:
        raise
    except Exception:
        logger.warning("PDF open failed", exc_info=True)
        raise AppError(422, "CORRUPT_FILE", "This PDF is damaged and cannot be opened.")
    if pages == 0:
        raise AppError(422, "CORRUPT_FILE", "This PDF has no pages.")
    if pages > max_pdf_pages:
        raise AppError(
            422, "TOO_MANY_PAGES", f"This PDF has {pages} pages. The limit is {max_pdf_pages}."
        )
    return pages
