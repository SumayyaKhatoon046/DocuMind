"""Save and load files together with their INDEX_SIGNING_KEY signature.

This is a thin wrapper around the Phase 1 helpers in integrity.py (compute_signature,
sig_path, verify_file). Nothing about the signing itself is changed here.
"""
import os
from collections.abc import Callable
from pathlib import Path

from app.security.integrity import compute_signature, sig_path, verify_file
from app.utils.atomic import atomic_write_bytes


def write_signed(path: Path, data: bytes) -> None:
    """Write `data` and its signature (<file>.sig)."""
    signature = compute_signature(data)  # raises 503 first if the key is missing/invalid
    atomic_write_bytes(path, data)
    atomic_write_bytes(sig_path(path), signature.encode("utf-8"))


def verified_path(path: Path) -> Path:
    """Return `path` only if its signature is valid. Otherwise raises INDEX_INTEGRITY_FAILED."""
    verify_file(path)
    return path


def read_signed(path: Path) -> bytes:
    """Verify the signature, then read the file."""
    return verified_path(path).read_bytes()


def write_signed_via(path: Path, writer: Callable[[Path], None]) -> None:
    """Like write_signed, for libraries that only write to a file path (faiss.write_index).

    `writer` writes to a temp path; we sign what it produced, then swap it into place.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        writer(tmp)
        signature = compute_signature(tmp.read_bytes())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    atomic_write_bytes(sig_path(path), signature.encode("utf-8"))
