"""Text cleaning: Unicode normalization, whitespace tidy-up, paragraph breaks kept."""
import re
import unicodedata

# Invisible characters that PDFs/Word like to sprinkle in. They break matching and embeddings.
_INVISIBLE = dict.fromkeys(
    map(ord, "​‌‍⁠﻿­"), None  # zero-width chars, BOM, soft hyphen
)
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")  # everything except \t and \n
_SPACES = re.compile(r"[ \t]+")
_BLANK_RUNS = re.compile(r"\n{3,}")


def clean_text(text: str) -> str:
    """Return tidy text. Single newlines and blank-line paragraph breaks are preserved."""
    # NFKC turns look-alikes into plain characters (e.g. the "fi" ligature -> "fi",
    # non-breaking space -> space) so the same word always has the same bytes.
    text = unicodedata.normalize("NFKC", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.translate(_INVISIBLE)
    text = _CONTROL.sub("", text)
    text = _SPACES.sub(" ", text)
    # Strip spaces at line ends/starts so "  \n  " lines count as truly blank lines.
    text = "\n".join(line.strip() for line in text.split("\n"))
    text = _BLANK_RUNS.sub("\n\n", text)  # at most one blank line in a row
    return text.strip()
