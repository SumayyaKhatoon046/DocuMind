"""Local-only INDEX_SIGNING_KEY rotation tooling.

This module is an operator tool. It is never imported by request handlers and it never
performs network, database or object-store operations.

Safety model
------------
* Dry run is the default and writes nothing under the storage tree.
* ``apply`` only ever replaces ``*.sig`` files, and only after verifying that the
  existing signature matches the currently configured old key.
* A verified, flushed and fsynced backup of the original signatures is written outside
  the storage tree before the first signature is replaced.
* ``rollback`` restores only signatures and always verifies the complete backup
  manifest before writing anything. It restores only the entries recorded in the
  backup; it does not claim to restore a universally old-key state.
* Symlinks, junctions and other reparse points are refused everywhere.
* ``apply`` and ``rollback`` take a fail-closed inter-process maintenance lock. Run
  them only while the application server is stopped; this tool does not coordinate
  with a running server.

Platform note (Windows)
-----------------------
On POSIX, files are opened with ``O_NOFOLLOW`` and checked again afterwards. On
Windows, the final path component is opened with ``FILE_FLAG_OPEN_REPARSE_POINT`` and
its attributes are checked at the handle level before any data is read, so a swapped
final-component symlink or reparse point is refused. Directory components are
validated and re-validated, but a local process that actively swaps ancestor
directories during execution cannot be fully excluded; the maintenance lock and the
requirement that the server be stopped are the mitigations for that residual race. The
tool does not claim to be immune to such a concurrent local attacker.

Key compatibility
-----------------
Key normalisation and validation mirror ``app.security.integrity`` exactly: the value
is ``.strip()``-ed, rejected if empty or prefixed with ``REPLACE_`` or shorter than 32
characters, then encoded as UTF-8. A regression test asserts this equivalence.

Authenticity limitation
-----------------------
Verification with the old key proves internal consistency with that key. It does not
prove that an artifact was never tampered with: if the old key and write access to the
storage location were both compromised, a forged artifact can pass verification.
"""

from __future__ import annotations

import getpass
import hashlib
import hmac
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

TOOL_NAME = "index-resign"
TOOL_VERSION = 1
BACKUP_TOOL = "index-resign-backup"
JOURNAL_TOOL = "index-resign-journal"

ARTIFACT_NAMES = ("documents.json", "chunks.json", "index.faiss")
SIGNATURE_NAMES = tuple(f"{name}.sig" for name in ARTIFACT_NAMES)

BACKUP_MANIFEST = "backup-manifest.json"
APPLY_JOURNAL = "apply-journal.json"
BACKUP_SIGS_DIR = "sigs"

CHUNK_SIZE = 1024 * 1024
MIN_KEY_LENGTH = 32
PLACEHOLDER_PREFIX = "REPLACE_"
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
MANIFEST_ALLOWANCE = 1024 * 1024
MIN_FREE_MARGIN = 16 * 1024 * 1024
SIG_READ_LIMIT = 4096

AUTHENTICITY_LIMITATION = (
    "Old-key verification proves only that an artifact is internally consistent with the "
    "old INDEX_SIGNING_KEY. It does not independently establish authenticity. If the old "
    "key and write access to the storage location were both compromised, a forged artifact "
    "can pass this verification. This tool does not prove that an artifact was never "
    "tampered with."
)

BACKUP_WARNING = (
    "The backup contains signature files and SHA-256 hashes only: no document data and no "
    "key material. It must still be stored in a protected location with appropriate access "
    "controls. A backup location outside the repository is recommended."
)

LOCK_DIR_NAME = "documind-index-resign-locks"
LOCK_SUFFIX = ".lock"

# Windows handle-level open constants.
_WIN_GENERIC_READ = 0x80000000
_WIN_FILE_READ_ATTRIBUTES = 0x00000080
_WIN_FILE_SHARE_ALL = 0x00000001 | 0x00000002 | 0x00000004
_WIN_OPEN_EXISTING = 3
_WIN_FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
_WIN_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_WIN_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000


# --------------------------------------------------------------------------- errors


class ResignError(Exception):
    """A safe, user-facing failure. Never contains key material."""

    exit_code = 2


class ConfigError(ResignError):
    exit_code = 2


class PathSafetyError(ResignError):
    exit_code = 2


class KeyConfigurationError(ResignError):
    exit_code = 3


class PartialApplyError(ResignError):
    exit_code = 4


class LockError(ResignError):
    exit_code = 5


class ArtifactParseError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# --------------------------------------------------------------------------- paths


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _json_bytes(obj) -> bytes:
    return json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False).encode("utf-8") + b"\n"


def _norm(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _same_path(left: Path, right: Path) -> bool:
    return _norm(left) == _norm(right)


def _is_within(child: Path, parent: Path) -> bool:
    child_s, parent_s = _norm(child), _norm(parent)
    try:
        return os.path.commonpath([child_s, parent_s]) == parent_s
    except ValueError:
        return False


def _is_reparse(path: Path) -> bool:
    """True for symlinks/junctions/reparse points, including broken links."""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    if os.name == "nt":
        try:
            st = path.lstat()
        except OSError:
            return False
        attrs = getattr(st, "st_file_attributes", 0)
        flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        if flag and attrs & flag:
            return True
        is_junction = getattr(path, "is_junction", None)
        if is_junction is not None:
            try:
                if is_junction():
                    return True
            except OSError:
                return True
    return False


def _canonical_session(value: str) -> str | None:
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError, TypeError):
        return None
    text = str(parsed)
    return text if text == value else None


def _resolve_candidate(path: Path) -> Path:
    candidate = Path(os.path.expanduser(str(path)))
    if candidate.exists() or candidate.is_symlink():
        if _is_reparse(candidate):
            raise PathSafetyError("The selected path is a link or reparse point.")
        try:
            return candidate.resolve(strict=True)
        except OSError:
            raise ConfigError("The selected path could not be resolved.") from None
    return candidate.resolve(strict=False)


def resolve_storage_root(storage_root: Path) -> Path:
    root = Path(storage_root)
    if not root.exists():
        raise ConfigError("The configured storage root does not exist.")
    if _is_reparse(root):
        raise PathSafetyError("The storage root is a link or reparse point.")
    if not root.is_dir():
        raise ConfigError("The configured storage root is not a directory.")
    return root.resolve(strict=True)


def sessions_root(storage_root: Path) -> Path:
    root = resolve_storage_root(storage_root)
    sessions = root / "sessions"
    if not sessions.exists():
        raise ConfigError("The storage root has no sessions directory.")
    if _is_reparse(sessions):
        raise PathSafetyError("The sessions directory is a link or reparse point.")
    if not sessions.is_dir():
        raise ConfigError("The sessions path is not a directory.")
    resolved = sessions.resolve(strict=True)
    if not _same_path(resolved, sessions) or not _is_within(resolved, root):
        raise PathSafetyError("The sessions directory escapes the storage root.")
    return resolved


def _windows_create_file(path: Path, *, access: int, flags: int):
    """Open a Windows path for attribute inspection without following reparse points."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _Info(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationLow", wintypes.DWORD),
            ("ftCreationHigh", wintypes.DWORD),
            ("ftAccessLow", wintypes.DWORD),
            ("ftAccessHigh", wintypes.DWORD),
            ("ftWriteLow", wintypes.DWORD),
            ("ftWriteHigh", wintypes.DWORD),
            ("volume", wintypes.DWORD),
            ("sizeHigh", wintypes.DWORD),
            ("sizeLow", wintypes.DWORD),
            ("links", wintypes.DWORD),
            ("indexHigh", wintypes.DWORD),
            ("indexLow", wintypes.DWORD),
        ]

    create = kernel32.CreateFileW
    create.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    create.restype = ctypes.c_void_p
    getinfo = kernel32.GetFileInformationByHandle
    getinfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(_Info)]
    getinfo.restype = wintypes.BOOL
    close = kernel32.CloseHandle
    close.argtypes = [ctypes.c_void_p]
    close.restype = wintypes.BOOL

    handle = create(
        str(path),
        access,
        _WIN_FILE_SHARE_ALL,
        None,
        _WIN_OPEN_EXISTING,
        flags,
        None,
    )
    invalid = ctypes.c_void_p(-1).value
    if handle is None or handle == invalid:
        raise PathSafetyError("A path could not be opened safely.")
    info = _Info()
    if not getinfo(handle, ctypes.byref(info)):
        close(handle)
        raise PathSafetyError("A path could not be inspected safely.")
    return kernel32, close, handle, info


def _windows_assert_not_reparse(path: Path) -> None:
    _, close, handle, info = _windows_create_file(
        path,
        access=_WIN_FILE_READ_ATTRIBUTES,
        flags=_WIN_FILE_FLAG_OPEN_REPARSE_POINT | _WIN_FILE_FLAG_BACKUP_SEMANTICS,
    )
    try:
        if info.dwFileAttributes & _WIN_FILE_ATTRIBUTE_REPARSE_POINT:
            raise PathSafetyError("A path is a link or reparse point.")
    finally:
        close(handle)


def _windows_open_regular(path: Path) -> int:
    import msvcrt

    _, close, handle, info = _windows_create_file(
        path,
        access=_WIN_GENERIC_READ,
        flags=_WIN_FILE_FLAG_OPEN_REPARSE_POINT,
    )
    if info.dwFileAttributes & _WIN_FILE_ATTRIBUTE_REPARSE_POINT:
        close(handle)
        raise PathSafetyError("A file is a link or reparse point.")
    fd = msvcrt.open_osfhandle(int(handle), os.O_RDONLY | getattr(os, "O_BINARY", 0))
    if fd == -1:
        close(handle)
        raise PathSafetyError("A file could not be opened safely.")
    return fd


def _windows_flush_directory(path: Path) -> None:
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel32.CreateFileW
        create.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        create.restype = ctypes.c_void_p
        close = kernel32.CloseHandle
        close.argtypes = [ctypes.c_void_p]
        close.restype = wintypes.BOOL
        flush = kernel32.FlushFileBuffers
        flush.argtypes = [ctypes.c_void_p]
        flush.restype = wintypes.BOOL
        handle = create(
            str(path),
            _WIN_GENERIC_READ | 0x40000000,
            _WIN_FILE_SHARE_ALL,
            None,
            _WIN_OPEN_EXISTING,
            _WIN_FILE_FLAG_BACKUP_SEMANTICS,
            None,
        )
        invalid = ctypes.c_void_p(-1).value
        if handle is None or handle == invalid:
            return
        try:
            flush(handle)
        finally:
            close(handle)
    except OSError:
        return


def _require_real_directory(path: Path, root: Path) -> None:
    if _is_reparse(path):
        raise PathSafetyError("A session directory is a link or reparse point.")
    if not path.is_dir():
        raise PathSafetyError("A session directory is not a directory.")
    if os.name == "nt":
        _windows_assert_not_reparse(path)
    resolved = path.resolve(strict=True)
    if not _is_within(resolved, root) or not _same_path(resolved, path):
        raise PathSafetyError("A session directory escapes the storage root.")


def _require_real_file(path: Path, root: Path) -> None:
    if _is_reparse(path):
        raise PathSafetyError("An artifact is a link or reparse point.")
    if not path.is_file():
        raise PathSafetyError("An artifact is not a regular file.")
    resolved = path.resolve(strict=True)
    if not _is_within(resolved, root) or not _same_path(resolved, path):
        raise PathSafetyError("An artifact escapes the storage root.")


def _safe_artifact_path(sessions: Path, session_id: str, label: str) -> Path:
    if _canonical_session(session_id) != session_id:
        raise PathSafetyError("A session identifier is not canonical.")
    if label not in ARTIFACT_NAMES and label not in SIGNATURE_NAMES:
        raise PathSafetyError("An unexpected artifact name was requested.")
    session_dir = sessions / session_id
    _require_real_directory(session_dir, sessions)
    target = session_dir / label
    if target.exists() or target.is_symlink():
        _require_real_file(target, sessions)
    return target


def _open_regular(path: Path) -> int:
    """Open a regular file read-only without following a swapped reparse point.

    POSIX uses ``O_NOFOLLOW`` for the final component. Windows opens the final
    component with ``FILE_FLAG_OPEN_REPARSE_POINT`` and inspects the handle before
    any byte is read, so a symlink or reparse point swapped in for the file is
    refused. Ancestor directories are validated and re-validated separately; the
    maintenance lock and the stopped-server rule mitigate a hostile process racing
    ancestor-directory replacement.
    """
    if os.name == "nt":
        fd = _windows_open_regular(path)
    else:
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        if nofollow:
            flags |= nofollow
        try:
            fd = os.open(str(path), flags)
        except OSError:
            raise PathSafetyError("A file could not be opened safely.") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise PathSafetyError("A file is not a regular file.")
        if _is_reparse(path):
            raise PathSafetyError("A file is a link or reparse point.")
    except Exception:
        os.close(fd)
        raise
    return fd


def _sha256_fd(fd: int) -> str:
    digest = hashlib.sha256()
    while True:
        block = os.read(fd, CHUNK_SIZE)
        if not block:
            break
        digest.update(block)
    return digest.hexdigest()


def sha256_file(path: Path) -> str:
    fd = _open_regular(path)
    try:
        return _sha256_fd(fd)
    finally:
        os.close(fd)


def hmac_file(path: Path, key: bytes) -> str:
    """Streaming HMAC-SHA256 over an exact file. Never loads the whole file."""
    mac = hmac.new(key, digestmod=hashlib.sha256)
    fd = _open_regular(path)
    try:
        while True:
            block = os.read(fd, CHUNK_SIZE)
            if not block:
                break
            mac.update(block)
    finally:
        os.close(fd)
    return mac.hexdigest()


def _read_small_text(path: Path, limit: int = SIG_READ_LIMIT) -> str:
    fd = _open_regular(path)
    try:
        raw = os.read(fd, limit + 1)
    finally:
        os.close(fd)
    if len(raw) > limit:
        raise ConfigError("A signature or manifest file is unexpectedly large.")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ConfigError("A text file could not be decoded.") from None


def _read_sig_text(path: Path) -> str:
    text = _read_small_text(path).strip()
    if not SHA256_RE.fullmatch(text):
        raise ConfigError("A stored signature is not a valid SHA-256 digest.")
    return text


def _read_bytes(path: Path) -> bytes:
    fd = _open_regular(path)
    with os.fdopen(fd, "rb") as handle:
        return handle.read()


def _fsync_directory(path: Path) -> None:
    """Best-effort directory flush; Windows uses FlushFileBuffers on a dir handle."""
    if os.name == "nt":
        _windows_flush_directory(path)
        return
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _durable_copy(source: Path, destination: Path) -> None:
    """Copy a signature and flush it (and its directory) to stable storage."""
    src_fd = _open_regular(source)
    try:
        try:
            dst_fd = os.open(
                str(destination),
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                0o600,
            )
        except OSError:
            raise ConfigError("A backup file could not be created.") from None
        try:
            handle = os.fdopen(dst_fd, "wb")
        except Exception:
            os.close(dst_fd)
            raise
        try:
            with handle:
                while True:
                    block = os.read(src_fd, CHUNK_SIZE)
                    if not block:
                        break
                    handle.write(block)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError:
            raise ConfigError("A backup file could not be written.") from None
    finally:
        os.close(src_fd)
    _fsync_directory(destination.parent)


def _atomic_write(path: Path, data: bytes) -> None:
    """Atomic replacement used for signatures, journals and manifests."""
    parent = path.parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise ConfigError("An output directory could not be created.") from None
    if _is_reparse(parent):
        raise PathSafetyError("An output directory is a link or reparse point.")
    if path.exists() or path.is_symlink():
        if _is_reparse(path):
            raise PathSafetyError("An output file is a link or reparse point.")
        if path.is_dir():
            raise ConfigError("An output path is a directory.")
    fd, temporary = tempfile.mkstemp(dir=str(parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            try:
                os.unlink(temporary)
            except OSError:
                pass
    _fsync_directory(parent)


def _atomic_write_signature(sig_path: Path, text: str, sessions: Path) -> None:
    parent = sig_path.parent
    session_id = _canonical_session(parent.name)
    if session_id is None or not _same_path(parent, sessions / session_id):
        raise PathSafetyError("A signature target is outside a canonical session directory.")
    if sig_path.name not in SIGNATURE_NAMES:
        raise PathSafetyError("A signature target has an unexpected name.")
    _require_real_directory(parent, sessions)
    if sig_path.exists() or sig_path.is_symlink():
        _require_real_file(sig_path, sessions)
    _atomic_write(sig_path, text.encode("ascii"))


def validate_key_text(value: str, role: str) -> bytes:
    """Normalise a key exactly as ``app.security.integrity`` does (F5)."""
    text = (value or "").strip()
    if not text or text.startswith(PLACEHOLDER_PREFIX) or len(text) < MIN_KEY_LENGTH:
        raise KeyConfigurationError(
            f"The {role} INDEX_SIGNING_KEY is missing, a placeholder, or shorter than "
            f"{MIN_KEY_LENGTH} characters."
        )
    return text.encode("utf-8")


# --------------------------------------------------------------------------- models


@dataclass(frozen=True)
class Issue:
    code: str
    message: str
    blocking: bool
    session_id: str | None = None
    artifact: str | None = None


@dataclass
class ArtifactRecord:
    session_id: str
    label: str
    relative_path: str
    path: Path
    sig_path: Path
    data_present: bool
    sig_present: bool
    sig_status: str
    status: str
    blocking: bool = False
    size_bytes: int | None = None
    sha256: str | None = None


@dataclass
class Inventory:
    storage_root: Path
    sessions_root: Path
    session_count: int
    entries: list[ArtifactRecord]
    issues: list[Issue]

    @property
    def has_blocking(self) -> bool:
        return any(issue.blocking for issue in self.issues) or any(
            entry.blocking for entry in self.entries
        )

    @property
    def blocking_issues(self) -> list[Issue]:
        return [issue for issue in self.issues if issue.blocking]

    @property
    def warnings(self) -> list[Issue]:
        return [issue for issue in self.issues if not issue.blocking]


# --------------------------------------------------------------------------- parsing


def _parse_registry(data: bytes, session_id: str):
    from app.schemas import DocumentOut

    try:
        payload = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        raise ArtifactParseError("parse_error") from None
    if not isinstance(payload, dict):
        raise ArtifactParseError("parse_error")
    if payload.get("session_id") != session_id:
        raise ArtifactParseError("session_mismatch")
    documents = payload.get("documents")
    if not isinstance(documents, list):
        raise ArtifactParseError("parse_error")
    try:
        return [DocumentOut.model_validate(item) for item in documents]
    except Exception:
        raise ArtifactParseError("parse_error") from None


def _parse_chunks(data: bytes, session_id: str):
    from app.rag.vector_store import STORE_VERSION, ChunkFile

    try:
        meta = ChunkFile.model_validate(json.loads(data))
    except Exception:
        raise ArtifactParseError("parse_error") from None
    if meta.version != STORE_VERSION:
        raise ArtifactParseError("parse_error")
    if meta.session_id != session_id:
        raise ArtifactParseError("session_mismatch")
    ids = [chunk.vector_id for chunk in meta.chunks]
    if len(set(ids)) != len(ids):
        raise ArtifactParseError("parse_error")
    return meta


def _parse_index(data: bytes):
    """Parse a FAISS index from bytes already read through a safe handle."""
    import faiss
    import numpy as np

    try:
        return faiss.deserialize_index(np.frombuffer(data, dtype=np.uint8))
    except Exception:
        raise ArtifactParseError("parse_error") from None


def _pair_mismatch(meta, index) -> bool:
    ids = [chunk.vector_id for chunk in meta.chunks]
    return index.d != meta.dimension or index.ntotal != len(ids) or len(set(ids)) != len(ids)


# --------------------------------------------------------------------------- inventory


def _check_uploads(
    sessions: Path, session_id: str, documents, issues: list[Issue]
) -> None:
    uploads = sessions / session_id / "uploads"
    if uploads.exists() or uploads.is_symlink():
        if _is_reparse(uploads):
            issues.append(
                Issue(
                    "upload_symlink",
                    "The uploads directory is a link; upload metadata was not inspected.",
                    False,
                    session_id,
                )
            )
            return
        if not uploads.is_dir():
            issues.append(
                Issue("upload_unreadable", "The uploads path is not a directory.", False, session_id)
            )
            return
    for document in documents:
        document_id = _canonical_session(document.document_id)
        if document_id is None:
            issues.append(
                Issue(
                    "upload_check_skipped",
                    "A registry document identifier is not canonical; upload metadata was skipped.",
                    False,
                    session_id,
                )
            )
            continue
        path = uploads / f"{document_id}.{document.file_type}"
        if path.exists() and _is_reparse(path):
            issues.append(
                Issue(
                    "upload_symlink",
                    "An upload is a link; it was not inspected.",
                    False,
                    session_id,
                    "upload",
                )
            )
            continue
        if not path.exists():
            issues.append(
                Issue(
                    "upload_missing",
                    "An upload referenced by the registry is missing; the re-index fallback is unavailable.",
                    False,
                    session_id,
                    "upload",
                )
            )
            continue
        try:
            size = path.stat().st_size
        except OSError:
            issues.append(
                Issue("upload_unreadable", "An upload could not be inspected.", False, session_id, "upload")
            )
            continue
        if size != document.size_bytes:
            issues.append(
                Issue(
                    "upload_size_mismatch",
                    "An upload size differs from the registry; upload contents were not read.",
                    False,
                    session_id,
                    "upload",
                )
            )


def _inventory_session(
    sessions: Path,
    session_id: str,
    old_key: bytes,
    new_key: bytes | None,
    issues: list[Issue],
) -> list[ArtifactRecord]:
    records: dict[str, ArtifactRecord] = {}
    parsed: dict[str, object] = {}

    for label in ARTIFACT_NAMES:
        try:
            path = _safe_artifact_path(sessions, session_id, label)
            sig_path = _safe_artifact_path(sessions, session_id, label + ".sig")
        except PathSafetyError:
            issues.append(
                Issue(
                    "path_escape",
                    "An artifact path is a link, reparse point, or escapes the storage root; it was refused.",
                    True,
                    session_id,
                    label,
                )
            )
            continue

        data_present = path.exists()
        sig_present = sig_path.exists()
        if not data_present and not sig_present:
            continue

        record = ArtifactRecord(
            session_id=session_id,
            label=label,
            relative_path=f"sessions/{session_id}/{label}",
            path=path,
            sig_path=sig_path,
            data_present=data_present,
            sig_present=sig_present,
            sig_status="absent",
            status="absent",
        )

        if data_present:
            try:
                record.size_bytes = path.stat().st_size
                record.sha256 = sha256_file(path)
            except (OSError, PathSafetyError):
                record.status = "unreadable"
                record.blocking = True
                issues.append(
                    Issue("unreadable", "An artifact could not be read.", True, session_id, label)
                )
                records[label] = record
                continue

        if sig_present:
            try:
                stored = _read_sig_text(sig_path)
            except (OSError, PathSafetyError, ConfigError):
                record.sig_status = "unreadable"
                record.status = "unreadable"
                record.blocking = True
                issues.append(
                    Issue("unreadable", "A signature could not be read.", True, session_id, label)
                )
                records[label] = record
                continue
            if not data_present:
                record.sig_status = "orphan_sig"
            else:
                old_match = hmac.compare_digest(stored, hmac_file(path, old_key))
                new_match = bool(new_key) and hmac.compare_digest(
                    stored, hmac_file(path, new_key)
                )
                if old_match:
                    record.sig_status = "valid_old"
                elif new_match:
                    record.sig_status = "valid_new"
                else:
                    record.sig_status = "invalid_sig"
        elif data_present:
            record.sig_status = "missing_sig"
        else:
            record.sig_status = "absent"

        if not data_present:
            record.status = "orphan_sig"
            record.blocking = True
            issues.append(
                Issue(
                    "orphan_sig",
                    "A signature exists without its data file; it was not signed or deleted.",
                    True,
                    session_id,
                    label,
                )
            )
            records[label] = record
            continue
        if not sig_present:
            record.status = "missing_sig"
            record.blocking = True
            issues.append(
                Issue(
                    "missing_sig",
                    "An artifact has no signature; it was not re-signed.",
                    True,
                    session_id,
                    label,
                )
            )
            records[label] = record
            continue
        if record.sig_status not in ("valid_old", "valid_new"):
            record.status = (
                "invalid_sig"
                if record.sig_status == "invalid_sig"
                else record.sig_status
            )
            record.blocking = True
            issues.append(
                Issue(
                    "invalid_sig",
                    "An artifact signature does not verify under the supplied key(s); it was not re-signed.",
                    True,
                    session_id,
                    label,
                )
            )
            records[label] = record
            continue

        record.status = record.sig_status
        try:
            raw = _read_bytes(path)
            if record.sha256 is None or not hmac.compare_digest(
                hashlib.sha256(raw).hexdigest(), record.sha256
            ):
                raise PathSafetyError("An artifact changed while it was being inspected.")
            if label == "documents.json":
                parsed[label] = _parse_registry(raw, session_id)
            elif label == "chunks.json":
                parsed[label] = _parse_chunks(raw, session_id)
            else:
                parsed[label] = _parse_index(raw)
        except ArtifactParseError as exc:
            record.status = exc.code
            record.blocking = True
            issues.append(
                Issue(
                    exc.code,
                    "An artifact could not be parsed or belongs to a different session; it was not re-signed.",
                    True,
                    session_id,
                    label,
                )
            )
        except (OSError, PathSafetyError):
            record.status = "unreadable"
            record.blocking = True
            issues.append(
                Issue("unreadable", "An artifact could not be read.", True, session_id, label)
            )

        records[label] = record

    chunks_record = records.get("chunks.json")
    index_record = records.get("index.faiss")
    registry_record = records.get("documents.json")

    if chunks_record is None and index_record is None and registry_record is None:
        issues.append(
            Issue("empty_session", "A session directory contains no artifacts.", False, session_id)
        )
        return []

    if chunks_record is None or index_record is None:
        present = chunks_record or index_record
        if present is not None and present.status in ("valid_old", "valid_new"):
            present.status = "incomplete_pair"
            present.blocking = True
            issues.append(
                Issue(
                    "incomplete_pair",
                    "Only one of chunks.json and index.faiss exists; the pair was not signed.",
                    True,
                    session_id,
                    present.label,
                )
            )
    else:
        chunks_parsed = parsed.get("chunks.json")
        index_parsed = parsed.get("index.faiss")
        if (
            chunks_record.status in ("valid_old", "valid_new")
            and index_record.status in ("valid_old", "valid_new")
            and chunks_parsed is not None
            and index_parsed is not None
            and _pair_mismatch(chunks_parsed, index_parsed)
        ):
            for record in (chunks_record, index_record):
                record.status = "pair_mismatch"
                record.blocking = True
            issues.append(
                Issue(
                    "pair_mismatch",
                    "The saved FAISS index and chunk metadata do not match; neither was signed.",
                    True,
                    session_id,
                    "chunks.json/index.faiss",
                )
            )

    if registry_record is None and (chunks_record is not None or index_record is not None):
        issues.append(
            Issue(
                "registry_missing",
                "Chunks or an index exist without documents.json; the session was not signed.",
                True,
                session_id,
                "documents.json",
            )
        )

    registry_documents = parsed.get("documents.json")
    chunks_meta = parsed.get("chunks.json")
    if registry_documents is not None and chunks_meta is not None:
        registry_ids = {document.document_id for document in registry_documents}
        chunk_ids = {chunk.document_id for chunk in chunks_meta.chunks}
        if not chunk_ids <= registry_ids:
            issues.append(
                Issue(
                    "registry_chunks_mismatch",
                    "Chunk metadata references a document that is not in the registry.",
                    False,
                    session_id,
                    "chunks.json",
                )
            )

    if registry_documents is not None:
        _check_uploads(sessions, session_id, registry_documents, issues)

    return list(records.values())


def build_inventory(
    storage_root: Path,
    old_key: bytes,
    new_key: bytes | None = None,
    *,
    backup_dir: Path | None = None,
) -> Inventory:
    root = resolve_storage_root(storage_root)
    sessions = sessions_root(root)
    entries: list[ArtifactRecord] = []
    issues: list[Issue] = []
    session_count = 0

    try:
        children = sorted(sessions.iterdir(), key=lambda item: item.name)
    except OSError:
        raise ConfigError("The sessions directory could not be read.") from None

    for child in children:
        if not child.is_dir() and not _is_reparse(child):
            issues.append(
                Issue(
                    "unexpected_entry",
                    "Ignoring a non-directory, non-link entry at the sessions root.",
                    False,
                )
            )
            continue
        if _is_reparse(child):
            issues.append(
                Issue(
                    "path_escape",
                    "A session-directory entry is a link or reparse point; it was refused.",
                    True,
                    child.name,
                )
            )
            continue
        session_id = _canonical_session(child.name)
        if session_id is None:
            issues.append(
                Issue(
                    "noncanonical_session",
                    "A directory whose name is not a canonical UUID may contain signed "
                    "artifacts. It was not rotated and blocks apply until it is accounted "
                    "for. It is never deleted or renamed automatically.",
                    True,
                    child.name,
                )
            )
            continue
        if not child.is_dir():
            issues.append(
                Issue(
                    "unexpected_entry",
                    "A canonical-named entry at the sessions root is not a directory.",
                    False,
                    session_id,
                )
            )
            continue
        try:
            resolved = child.resolve(strict=True)
        except OSError:
            issues.append(
                Issue("unreadable", "A session directory could not be resolved.", True, session_id)
            )
            continue
        if not _is_within(resolved, sessions) or not _same_path(resolved, child):
            issues.append(
                Issue(
                    "path_escape",
                    "A session directory escapes the storage root; it was refused.",
                    True,
                    session_id,
                )
            )
            continue
        if backup_dir is not None and _is_within(resolved, backup_dir):
            issues.append(
                Issue(
                    "path_escape",
                    "A session directory resolves inside the backup directory; it was refused.",
                    True,
                    session_id,
                )
            )
            continue

        session_count += 1
        entries.extend(_inventory_session(sessions, session_id, old_key, new_key, issues))

    entries.sort(key=lambda item: (item.session_id, ARTIFACT_NAMES.index(item.label)))
    return Inventory(
        storage_root=root,
        sessions_root=sessions,
        session_count=session_count,
        entries=entries,
        issues=issues,
    )


# --------------------------------------------------------------------------- reports


def _status_summary(inventory: Inventory) -> dict[str, int]:
    counts = Counter(entry.status for entry in inventory.entries)
    return dict(sorted(counts.items()))


def manifest_for(inventory: Inventory, mode: str) -> dict:
    grouped: dict[str, list[dict]] = {}
    for entry in inventory.entries:
        grouped.setdefault(entry.session_id, []).append(
            {
                "label": entry.label,
                "relative_path": entry.relative_path,
                "size_bytes": entry.size_bytes,
                "sha256": entry.sha256,
                "signature": entry.sig_status,
                "status": entry.status,
                "blocking": entry.blocking,
            }
        )
    sessions = [
        {"session_id": session_id, "artifacts": sorted(items, key=lambda item: item["label"])}
        for session_id, items in sorted(grouped.items())
    ]
    blocking_issues = inventory.blocking_issues
    warnings = inventory.warnings
    return {
        "tool": TOOL_NAME,
        "version": TOOL_VERSION,
        "mode": mode,
        "created_at": _now(),
        "storage_root": str(inventory.storage_root),
        "sessions_root": str(inventory.sessions_root),
        "sessions": sessions,
        "issues": [
            {
                "session_id": issue.session_id,
                "artifact": issue.artifact,
                "code": issue.code,
                "message": issue.message,
                "blocking": issue.blocking,
            }
            for issue in inventory.issues
        ],
        "summary": {
            "sessions": inventory.session_count,
            "artifacts": len(inventory.entries),
            "statuses": _status_summary(inventory),
            "blocking_issues": len(blocking_issues),
            "warnings": len(warnings),
        },
        "authenticity_limitation": AUTHENTICITY_LIMITATION,
        "backup_warning": BACKUP_WARNING,
    }


def format_report(inventory: Inventory, mode: str, extra_lines: list[str] | None = None) -> str:
    lines = [
        f"Mode: {mode}",
        f"Storage root: {inventory.storage_root}",
        f"Sessions scanned: {inventory.session_count}",
        f"Artifacts inspected: {len(inventory.entries)}",
    ]
    statuses = _status_summary(inventory)
    lines.append(
        "Statuses: " + (", ".join(f"{name}={count}" for name, count in statuses.items()) or "none")
    )

    blocking = inventory.blocking_issues
    if blocking:
        lines.append("Blocking issues:")
        for issue in blocking[:200]:
            location = "/".join(part for part in (issue.session_id, issue.artifact) if part)
            lines.append(f"  - {issue.code} at {location}: {issue.message}")
        if len(blocking) > 200:
            lines.append(f"  - ... and {len(blocking) - 200} more blocking issue(s)")
    else:
        lines.append("Blocking issues: none")

    warnings = inventory.warnings
    if warnings:
        lines.append("Warnings:")
        for issue in warnings[:200]:
            location = "/".join(part for part in (issue.session_id, issue.artifact) if part)
            lines.append(f"  - {issue.code} at {location}: {issue.message}")
        if len(warnings) > 200:
            lines.append(f"  - ... and {len(warnings) - 200} more warning(s)")

    if extra_lines:
        lines.extend(extra_lines)

    lines.append("")
    lines.append("Authenticity limitation: " + AUTHENTICITY_LIMITATION)
    lines.append("Backup guidance: " + BACKUP_WARNING)
    return "\n".join(lines)


# --------------------------------------------------------------------------- manifests


def write_manifest(path: Path, inventory: Inventory, mode: str) -> Path:
    target = _resolve_candidate(Path(path))
    if _is_within(target, inventory.sessions_root):
        raise ConfigError("The manifest path must be outside the sessions directory.")
    if target.exists() and (target.is_dir() or _is_reparse(target)):
        raise ConfigError("The manifest path is not a writable regular file target.")
    _atomic_write(target, _json_bytes(manifest_for(inventory, mode)))
    return target


# --------------------------------------------------------------------------- backup


@dataclass(frozen=True)
class BackupEntry:
    relative_path: str
    sha256_sig: str
    sha256_data: str


def validate_backup_location(storage_root: Path, backup_dir: Path) -> Path:
    root = resolve_storage_root(storage_root)
    backup = _resolve_candidate(Path(backup_dir))
    if _is_within(backup, root) or _is_within(root, backup):
        raise ConfigError(
            "The backup directory must not equal, be inside, or be an ancestor of the storage root."
        )
    if _is_within(backup, sessions_root(root)):
        raise ConfigError("The backup directory must not be inside the sessions directory.")
    if backup.exists():
        if _is_reparse(backup):
            raise PathSafetyError("The backup directory is a link or reparse point.")
        if not backup.is_dir():
            raise ConfigError("The backup path exists but is not a directory.")
    return backup


def _prepare_backup_dir(backup: Path, records: list[ArtifactRecord]) -> None:
    created = not backup.exists()
    try:
        backup.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise ConfigError("The backup directory could not be created.") from None
    try:
        # F6: revalidate the directory that may have appeared since the earlier check.
        if _is_reparse(backup) or not backup.is_dir():
            raise PathSafetyError("The backup directory is a link or reparse point.")
        if any(backup.iterdir()):
            raise ConfigError("The backup directory is not empty; choose a new empty directory.")
        probe = backup / f".write-probe-{os.getpid()}"
        try:
            probe_fd = os.open(
                str(probe),
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                0o600,
            )
        except OSError:
            raise ConfigError("The backup directory is not writable.") from None
        try:
            os.write(probe_fd, b"probe")
            os.fsync(probe_fd)
        finally:
            os.close(probe_fd)
        probe.unlink()
        _fsync_directory(backup)
        signature_bytes = 0
        for record in records:
            try:
                signature_bytes += record.sig_path.stat().st_size
            except OSError:
                raise ConfigError("A signature file could not be measured.") from None
        required = 2 * signature_bytes + MANIFEST_ALLOWANCE
        free = shutil.disk_usage(backup).free
        if free < required + MIN_FREE_MARGIN:
            raise ConfigError(
                "The backup destination does not have enough free space "
                f"(required about {required + MIN_FREE_MARGIN} bytes, available {free})."
            )
    except Exception:
        if created:
            try:
                backup.rmdir()
            except OSError:
                pass
        raise


def _create_signature_backup(backup: Path, records: list[ArtifactRecord]) -> list[BackupEntry]:
    sigs_root = backup / BACKUP_SIGS_DIR
    try:
        sigs_root.mkdir()
    except OSError:
        raise ConfigError("The backup signature directory could not be created.") from None
    if _is_reparse(sigs_root) or not sigs_root.is_dir():
        raise PathSafetyError("The backup signature directory is a link or reparse point.")
    entries: list[BackupEntry] = []
    for record in records:
        relative_path = record.relative_path + ".sig"
        destination = sigs_root / Path(*relative_path.split("/"))
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            raise ConfigError("A backup signature directory could not be created.") from None
        # F6: validate each newly created directory immediately before writing into it.
        if _is_reparse(destination.parent) or not destination.parent.is_dir():
            raise PathSafetyError("A backup directory is a link or reparse point.")
        if destination.exists() or destination.is_symlink():
            raise ConfigError("A backup signature destination already exists.")
        # F2: write through a fresh handle, flush and fsync before continuing.
        _durable_copy(record.sig_path, destination)
        digest = sha256_file(destination)
        if not hmac.compare_digest(digest, sha256_file(record.sig_path)):
            raise ConfigError("A backup signature did not match the original; no signature was changed.")
        entries.append(
            BackupEntry(
                relative_path=relative_path,
                sha256_sig=digest,
                sha256_data=record.sha256 or "",
            )
        )
    _fsync_directory(sigs_root)
    return entries


def _write_backup_manifest(backup: Path, root: Path, entries: list[BackupEntry]) -> None:
    payload = {
        "tool": BACKUP_TOOL,
        "version": 1,
        "created_at": _now(),
        "storage_root": str(root),
        "entries": [
            {
                "relative_path": entry.relative_path,
                "sha256_sig": entry.sha256_sig,
                "sha256_data": entry.sha256_data,
            }
            for entry in entries
        ],
        "authenticity_limitation": AUTHENTICITY_LIMITATION,
        "backup_warning": BACKUP_WARNING,
    }
    target = backup / BACKUP_MANIFEST
    _atomic_write(target, _json_bytes(payload))
    try:
        parsed = json.loads(_read_small_text(target, limit=4 * 1024 * 1024))
    except (ValueError, ConfigError):
        raise ConfigError("The backup manifest could not be read back.") from None
    if not isinstance(parsed, dict):
        raise ConfigError("The backup manifest did not verify after writing.")
    written = parsed.get("entries")
    if not isinstance(written, list) or len(written) != len(entries):
        raise ConfigError("The backup manifest did not verify after writing.")
    for raw, entry in zip(written, entries):
        if not isinstance(raw, dict) or (
            raw.get("relative_path") != entry.relative_path
            or raw.get("sha256_sig") != entry.sha256_sig
            or raw.get("sha256_data") != entry.sha256_data
        ):
            raise ConfigError("The backup manifest did not verify after writing.")


def _signature_relative_path(value: str) -> tuple[str, str]:
    if not isinstance(value, str) or not value:
        raise ConfigError("A backup manifest contains an invalid path.")
    if "\\" in value or "\x00" in value or value.startswith("/"):
        raise ConfigError("A backup manifest path is absolute or contains a backslash.")
    parts = value.split("/")
    if len(parts) != 3 or parts[0] != "sessions":
        raise ConfigError("A backup manifest path is outside the sessions directory.")
    session_id = _canonical_session(parts[1])
    if session_id is None or session_id != parts[1]:
        raise ConfigError("A backup manifest path does not use a canonical session UUID.")
    name = parts[2]
    if name not in SIGNATURE_NAMES:
        raise ConfigError("A backup manifest path does not name a known signature.")
    return session_id, name[: -len(".sig")]


def _walk_tree(root: Path) -> tuple[set[str], set[str]]:
    """Return (files, directories) relative to ``root``, refusing links/reparse points."""
    files: set[str] = set()
    directories: set[str] = set()
    for directory, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(directory)
        for name in list(dirnames):
            path = base / name
            if _is_reparse(path):
                raise ConfigError("The backup contains a link or reparse point directory.")
            directories.add(path.relative_to(root).as_posix())
        for name in filenames:
            path = base / name
            if _is_reparse(path):
                raise ConfigError("The backup contains a link or reparse point file.")
            if not path.is_file():
                raise ConfigError("The backup contains a non-regular file.")
            files.add(path.relative_to(root).as_posix())
    return files, directories


def _validate_backup_tree(
    backup: Path, expected_signatures, *, allow_journal: bool
) -> None:
    """F9: reject anything in the backup that is not a manifest, sigs, or journal."""
    if _is_reparse(backup) or not backup.is_dir():
        raise ConfigError("The backup directory is missing or unsafe.")
    allowed = {BACKUP_MANIFEST, BACKUP_SIGS_DIR}
    if allow_journal:
        allowed.add(APPLY_JOURNAL)
    try:
        children = list(backup.iterdir())
    except OSError:
        raise ConfigError("The backup directory could not be inspected.") from None
    present: set[str] = set()
    for child in children:
        if child.name not in allowed:
            raise ConfigError("The backup directory contains an unexpected entry.")
        if _is_reparse(child):
            raise ConfigError("The backup directory contains a link or reparse point.")
        present.add(child.name)
    if BACKUP_MANIFEST not in present:
        raise ConfigError("The backup manifest is missing.")
    if BACKUP_SIGS_DIR not in present:
        raise ConfigError("The backup signature directory is missing.")
    sigs = backup / BACKUP_SIGS_DIR
    if _is_reparse(sigs) or not sigs.is_dir():
        raise ConfigError("The backup signature directory is missing or unsafe.")
    files, directories = _walk_tree(sigs)
    expected = set(expected_signatures)
    if files != expected:
        raise ConfigError("The backup signature files do not match the manifest exactly.")
    expected_directories: set[str] = set()
    for relative in expected:
        parts = relative.split("/")[:-1]
        for index in range(1, len(parts) + 1):
            expected_directories.add("/".join(parts[:index]))
    if directories != expected_directories:
        raise ConfigError("The backup contains unexpected directories.")


@dataclass(frozen=True)
class _ManifestEntry:
    session_id: str
    label: str
    relative_path: str
    sha256_sig: str
    sha256_data: str


def _load_backup_manifest(backup: Path) -> list[_ManifestEntry]:
    manifest_path = backup / BACKUP_MANIFEST
    if not manifest_path.exists() or _is_reparse(manifest_path):
        raise ConfigError("The backup manifest is missing or is a link.")
    try:
        payload = json.loads(_read_small_text(manifest_path, limit=4 * 1024 * 1024))
    except (ValueError, ConfigError):
        raise ConfigError("The backup manifest is malformed.") from None
    if not isinstance(payload, dict):
        raise ConfigError("The backup manifest is not an object.")
    allowed = {
        "tool",
        "version",
        "created_at",
        "storage_root",
        "entries",
        "authenticity_limitation",
        "backup_warning",
    }
    if set(payload) - allowed:
        raise ConfigError("The backup manifest contains unexpected fields.")
    if payload.get("tool") != BACKUP_TOOL or payload.get("version") != 1:
        raise ConfigError("The backup manifest has an unexpected tool name or version.")
    raw_entries = payload.get("entries")
    if not isinstance(raw_entries, list) or not raw_entries:
        raise ConfigError("The backup manifest has no entries.")

    entries: list[_ManifestEntry] = []
    seen: set[str] = set()
    for raw in raw_entries:
        if not isinstance(raw, dict) or set(raw) != {
            "relative_path",
            "sha256_sig",
            "sha256_data",
        }:
            raise ConfigError("A backup manifest entry is malformed or has unexpected fields.")
        relative_path = raw["relative_path"]
        session_id, label = _signature_relative_path(relative_path)
        if relative_path in seen:
            raise ConfigError("The backup manifest contains duplicate entries.")
        seen.add(relative_path)
        sha_sig = raw["sha256_sig"]
        sha_data = raw["sha256_data"]
        if not isinstance(sha_sig, str) or not SHA256_RE.fullmatch(sha_sig):
            raise ConfigError("A backup manifest signature hash is malformed.")
        if not isinstance(sha_data, str) or not SHA256_RE.fullmatch(sha_data):
            raise ConfigError("A backup manifest data hash is malformed.")
        entries.append(
            _ManifestEntry(
                session_id=session_id,
                label=label,
                relative_path=relative_path,
                sha256_sig=sha_sig,
                sha256_data=sha_data,
            )
        )
    return entries


@dataclass(frozen=True)
class _RollbackItem:
    entry: _ManifestEntry
    backup_sig: Path
    target_sig: Path
    data_path: Path


def _preflight_rollback(
    backup: Path, sessions: Path, entries: list[_ManifestEntry], old_key: bytes
) -> list[_RollbackItem]:
    sigs_root = backup / BACKUP_SIGS_DIR
    if not sigs_root.exists() or _is_reparse(sigs_root) or not sigs_root.is_dir():
        raise ConfigError("The backup signature directory is missing or unsafe.")
    actual, _ = _walk_tree(sigs_root)
    expected = {entry.relative_path for entry in entries}
    if actual != expected:
        raise ConfigError("The backup signature files do not match the manifest exactly.")

    items: list[_RollbackItem] = []
    for entry in entries:
        backup_sig = sigs_root / Path(*entry.relative_path.split("/"))
        if _is_reparse(backup_sig) or not backup_sig.is_file():
            raise ConfigError("A backup signature file is missing or unsafe.")
        if not hmac.compare_digest(sha256_file(backup_sig), entry.sha256_sig):
            raise ConfigError("A backup signature file does not match its recorded hash.")
        try:
            data_path = _safe_artifact_path(sessions, entry.session_id, entry.label)
            target_sig = _safe_artifact_path(sessions, entry.session_id, entry.label + ".sig")
        except PathSafetyError:
            raise ConfigError("A backup manifest entry is outside the safe storage tree.") from None
        if not data_path.exists():
            raise ConfigError("A data file required by the backup is missing.")
        if not hmac.compare_digest(sha256_file(data_path), entry.sha256_data):
            raise ConfigError("A data file changed since the backup was created; rollback was refused.")
        stored = _read_sig_text(backup_sig)
        if not hmac.compare_digest(stored, hmac_file(data_path, old_key)):
            raise ConfigError(
                "A backup signature does not verify against the supplied old key; "
                "no signature was restored."
            )
        items.append(
            _RollbackItem(
                entry=entry,
                backup_sig=backup_sig,
                target_sig=target_sig,
                data_path=data_path,
            )
        )
    return items


# --------------------------------------------------------------------------- journal


def _journal_entry(status: str = "pending", error: str | None = None) -> dict:
    return {"status": status, "error": error}


def _new_journal(root: Path, backup: Path, records: list[ArtifactRecord]) -> dict:
    return {
        "tool": JOURNAL_TOOL,
        "version": 1,
        "created_at": _now(),
        "updated_at": _now(),
        "status": "in_progress",
        "complete": False,
        "storage_root": str(root),
        "backup_dir": str(backup),
        "entries": [
            {"relative_path": record.relative_path + ".sig", **_journal_entry()}
            for record in records
        ],
        "authenticity_limitation": AUTHENTICITY_LIMITATION,
    }


def _write_journal(path: Path, journal: dict) -> None:
    journal["updated_at"] = _now()
    _atomic_write(path, _json_bytes(journal))


def _set_journal_entry(journal: dict, relative_path: str, status: str, error: str | None = None) -> None:
    for entry in journal["entries"]:
        if entry["relative_path"] == relative_path:
            entry["status"] = status
            entry["error"] = error
            return
    raise ConfigError("An apply journal entry is missing.")


def _load_journal(path: Path) -> dict:
    if _is_reparse(path):
        raise ConfigError("The apply journal is a link.")
    try:
        payload = json.loads(_read_small_text(path, limit=4 * 1024 * 1024))
    except (ValueError, ConfigError):
        raise ConfigError("The apply journal is malformed. Manual recovery is required.") from None
    if not isinstance(payload, dict):
        raise ConfigError("The apply journal is malformed. Manual recovery is required.")
    required = {"tool", "version", "status", "complete", "entries"}
    if not required <= set(payload):
        raise ConfigError("The apply journal is missing required fields. Manual recovery is required.")
    if payload.get("tool") != JOURNAL_TOOL or payload.get("version") != 1:
        raise ConfigError("The apply journal has an unexpected tool name or version.")
    if payload.get("status") not in {"in_progress", "completed", "failed"}:
        raise ConfigError("The apply journal has an unexpected status.")
    if not isinstance(payload.get("complete"), bool):
        raise ConfigError("The apply journal has an invalid completion flag.")
    raw_entries = payload.get("entries")
    if not isinstance(raw_entries, list) or not raw_entries:
        raise ConfigError("The apply journal has no entries.")
    seen: set[str] = set()
    for raw in raw_entries:
        if not isinstance(raw, dict) or not {"relative_path", "status"} <= set(raw):
            raise ConfigError("The apply journal has a malformed entry.")
        if set(raw) - {"relative_path", "status", "error"}:
            raise ConfigError("The apply journal has an entry with unexpected fields.")
        relative_path = raw["relative_path"]
        _signature_relative_path(relative_path)
        if relative_path in seen:
            raise ConfigError("The apply journal contains duplicate entries.")
        seen.add(relative_path)
        if raw["status"] not in {"pending", "completed", "failed"}:
            raise ConfigError("The apply journal has an unexpected entry status.")
        if raw.get("error") is not None and not isinstance(raw.get("error"), str):
            raise ConfigError("The apply journal has an invalid error field.")
    return payload


def _journal_incomplete(journal: dict) -> bool:
    return not (journal.get("complete") is True and journal.get("status") == "completed")


def _manual_recovery_message(backup: Path) -> str:
    return (
        "An incomplete apply journal was found at "
        f"{backup / APPLY_JOURNAL}. This tool will not continue or automatically roll back a "
        "partial apply. Inspect the journal and the verified backup. To restore the original "
        "signatures explicitly, run: --rollback --backup-dir <dir> --old-key-env <OLD_KEY_VAR> "
        "--acknowledge-incomplete-apply. No files were changed by this run."
    )


def _inspect_apply_state(backup: Path, root: Path) -> str:
    """Classify an existing backup as 'absent', 'empty' or 'completed'.

    Raises for unsafe, incomplete, malformed or foreign-backup state. A completed
    backup is only trusted after its manifest and full tree verify.
    """
    if not backup.exists():
        return "absent"
    if _is_reparse(backup) or not backup.is_dir():
        raise ConfigError("The backup path is not a safe directory.")
    try:
        contents = list(backup.iterdir())
    except OSError:
        raise ConfigError("The backup directory could not be inspected.") from None
    if not contents:
        return "empty"
    journal_path = backup / APPLY_JOURNAL
    if not journal_path.exists():
        raise ConfigError(
            "The backup directory is not empty and has no apply journal; choose a new empty directory."
        )
    journal = _load_journal(journal_path)
    recorded_root = journal.get("storage_root")
    if isinstance(recorded_root, str) and recorded_root:
        try:
            same_root = _norm(Path(recorded_root)) == _norm(root)
        except (TypeError, ValueError):
            same_root = False
        if not same_root:
            raise ConfigError("The apply journal belongs to a different storage root.")
    if _journal_incomplete(journal):
        raise ConfigError(_manual_recovery_message(backup))
    entries = _load_backup_manifest(backup)
    _validate_backup_tree(
        backup, {entry.relative_path for entry in entries}, allow_journal=True
    )
    return "completed"


# --------------------------------------------------------------------------- maintenance lock


def lock_path(storage_root: Path) -> Path:
    digest = hashlib.sha256(_norm(storage_root).encode("utf-8")).hexdigest()[:32]
    return Path(tempfile.gettempdir()) / LOCK_DIR_NAME / f"{digest}{LOCK_SUFFIX}"


def _lock_file(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
            os.fsync(fd)
            os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_file(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


def _lock_owner(path: Path) -> str | None:
    try:
        payload = json.loads(_read_small_text(path, limit=64 * 1024))
    except (ValueError, OSError, ResignError):
        return None
    if not isinstance(payload, dict):
        return None
    pid = payload.get("pid")
    created = payload.get("created_at")
    if isinstance(pid, int) and pid > 0:
        if isinstance(created, str):
            return f"pid {pid}, started {created}"
        return f"pid {pid}"
    return None


class _MaintenanceLock:
    """Fail-closed OS-level exclusive lock; never broken automatically."""

    def __init__(self, storage_root: Path) -> None:
        self._path = lock_path(storage_root)
        self._fd: int | None = None

    def __enter__(self) -> "_MaintenanceLock":
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(self._path), os.O_RDWR | os.O_CREAT, 0o600)
        except OSError:
            raise LockError("The maintenance lock file could not be created.") from None
        try:
            _lock_file(fd)
        except OSError:
            owner = _lock_owner(self._path)
            os.close(fd)
            detail = f" (held by {owner})" if owner else ""
            raise LockError(
                "Another index-resign apply/rollback holds the maintenance lock"
                f"{detail}. Stop the application server, wait for the other run to finish, "
                "then retry. The OS releases this lock automatically when its process exits; "
                "the lock is never broken automatically."
            ) from None
        self._fd = fd
        try:
            payload = _json_bytes(
                {
                    "tool": TOOL_NAME,
                    "version": TOOL_VERSION,
                    "pid": os.getpid(),
                    "created_at": _now(),
                }
            )
            os.lseek(fd, 0, os.SEEK_SET)
            remaining = memoryview(payload)
            while remaining:
                written = os.write(fd, remaining)
                remaining = remaining[written:]
            os.ftruncate(fd, len(payload))
            os.fsync(fd)
        except OSError:
            pass
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        fd = self._fd
        self._fd = None
        if fd is not None:
            try:
                _unlock_file(fd)
            except OSError:
                pass
            finally:
                os.close(fd)
        return False


def maintenance_lock(storage_root: Path) -> _MaintenanceLock:
    return _MaintenanceLock(storage_root)


# --------------------------------------------------------------------------- apply


@dataclass
class ApplyResult:
    changed: int
    skipped: int
    backup_dir: Path | None
    journal_path: Path | None
    report: str


@dataclass
class RollbackResult:
    restored: int
    report: str


def _revalidate_original(record: ArtifactRecord, sessions: Path, old_key: bytes) -> None:
    path = _safe_artifact_path(sessions, record.session_id, record.label)
    if not path.exists():
        raise PartialApplyError("An artifact disappeared during apply.")
    if record.sha256 is None or not hmac.compare_digest(sha256_file(path), record.sha256):
        raise PartialApplyError("An artifact changed during apply; no signature was replaced.")
    stored = _read_sig_text(record.sig_path)
    if not hmac.compare_digest(stored, hmac_file(path, old_key)):
        raise PartialApplyError("An original signature no longer verifies; no new signature was written.")


def _write_optional_manifest(
    manifest_path: Path | None, inventory: Inventory, mode: str
) -> str | None:
    """Write the optional report; return a warning when only the report failed.

    F7: a successful rotation must not be reported as a failed rotation merely
    because an optional manifest could not be written.
    """
    if manifest_path is None:
        return None
    try:
        write_manifest(manifest_path, inventory, mode)
    except Exception as exc:
        detail = str(exc) if isinstance(exc, ResignError) else type(exc).__name__
        return (
            f"The optional manifest could not be written ({detail}). The rotation itself "
            "succeeded; no signature state was affected by this report failure."
        )
    return None


def _verify_completed_backup(
    entries: list[_ManifestEntry], sessions: Path, new_key: bytes
) -> None:
    """F4: prove a recorded completed rotation still matches the live tree."""
    for entry in entries:
        try:
            data_path = _safe_artifact_path(sessions, entry.session_id, entry.label)
            sig_path = _safe_artifact_path(sessions, entry.session_id, entry.label + ".sig")
        except PathSafetyError:
            raise ConfigError(
                "The completed rotation backup no longer maps to safe storage paths."
            ) from None
        if not data_path.exists() or not sig_path.exists():
            raise ConfigError(
                "A completed rotation backup does not match the current storage tree."
            )
        if not hmac.compare_digest(sha256_file(data_path), entry.sha256_data):
            raise ConfigError(
                "A data file changed since the recorded rotation; the completed backup is "
                "stale and cannot be reused."
            )
        if not hmac.compare_digest(_read_sig_text(sig_path), hmac_file(data_path, new_key)):
            raise ConfigError(
                "The completed rotation backup does not match the current signatures; "
                "choose a new backup directory instead of reusing it."
            )


def apply_rotation(
    storage_root: Path,
    old_key_text: str,
    new_key_text: str,
    backup_dir: Path,
    *,
    manifest_path: Path | None = None,
) -> ApplyResult:
    old_key = validate_key_text(old_key_text, "old")
    new_key = validate_key_text(new_key_text, "new")
    if hmac.compare_digest(old_key, new_key):
        raise KeyConfigurationError("The new INDEX_SIGNING_KEY must differ from the old key.")

    root = resolve_storage_root(storage_root)
    # F3: fail-closed inter-process lock held for the whole mutation.
    with maintenance_lock(root):
        return _apply_rotation_locked(root, old_key, new_key, backup_dir, manifest_path)


def _apply_rotation_locked(
    root: Path,
    old_key: bytes,
    new_key: bytes,
    backup_dir: Path,
    manifest_path: Path | None,
) -> ApplyResult:
    sessions = sessions_root(root)
    backup = validate_backup_location(root, backup_dir)
    if manifest_path is not None:
        manifest_target = _resolve_candidate(Path(manifest_path))
        if _is_within(manifest_target, backup):
            raise ConfigError("The manifest path must not be inside the backup directory.")
    state = _inspect_apply_state(backup, root)

    inventory = build_inventory(root, old_key, new_key, backup_dir=backup)
    if inventory.has_blocking:
        raise ResignError(
            format_report(
                inventory,
                "apply",
                [
                    "Apply refused: blocking integrity issues remain. No backup was created "
                    "and no signature was changed."
                ],
            )
        )

    to_change = [entry for entry in inventory.entries if entry.status == "valid_old"]
    skipped = sum(1 for entry in inventory.entries if entry.status == "valid_new")

    # F4: recognise a genuinely completed rotation without overwriting its backup.
    if state == "completed":
        entries = _load_backup_manifest(backup)
        if to_change:
            raise ConfigError(
                "The backup directory already holds a completed rotation. Reusing it would "
                "overwrite the original verified backup, so this run was refused. Choose a "
                "new empty backup directory for any remaining signatures."
            )
        _verify_completed_backup(entries, sessions, new_key)
        journal_path = backup / APPLY_JOURNAL
        manifest_warning = _write_optional_manifest(manifest_path, inventory, "apply")
        extra = [
            "A completed rotation was recognized for this backup directory.",
            "Signatures changed: 0",
            f"Already re-signed (skipped): {skipped}",
            f"Verified backup preserved: {backup}",
            f"Apply journal: {journal_path}",
            "No files were modified and the original verified backup was not overwritten.",
        ]
        if manifest_warning:
            extra.append(f"Report warning: {manifest_warning}")
        return ApplyResult(
            changed=0,
            skipped=skipped,
            backup_dir=backup,
            journal_path=journal_path,
            report=format_report(inventory, "apply", extra),
        )

    if not to_change:
        manifest_warning = _write_optional_manifest(manifest_path, inventory, "apply")
        extra = [
            "No signatures need rotation. No backup directory was created.",
            "No files were modified.",
        ]
        if manifest_warning:
            extra.append(f"Report warning: {manifest_warning}")
        return ApplyResult(
            changed=0,
            skipped=skipped,
            backup_dir=None,
            journal_path=None,
            report=format_report(inventory, "apply", extra),
        )

    _prepare_backup_dir(backup, to_change)
    backup_entries = _create_signature_backup(backup, to_change)
    _write_backup_manifest(backup, root, backup_entries)

    journal = _new_journal(root, backup, to_change)
    journal_path = backup / APPLY_JOURNAL
    _write_journal(journal_path, journal)

    changed_count = 0
    for record in to_change:
        try:
            _revalidate_original(record, sessions, old_key)
            new_signature = hmac_file(record.path, new_key)
            _atomic_write_signature(record.sig_path, new_signature, sessions)
            if not hmac.compare_digest(
                _read_sig_text(record.sig_path), hmac_file(record.path, new_key)
            ):
                raise PartialApplyError("A new signature did not verify after writing.")
            if record.sha256 is None or not hmac.compare_digest(
                sha256_file(record.path), record.sha256
            ):
                raise PartialApplyError("A data file changed during apply.")
        except Exception:
            try:
                _set_journal_entry(journal, record.relative_path + ".sig", "failed")
                _write_journal(journal_path, journal)
            except Exception:
                pass
            # F8: report how many signatures were actually replaced.
            raise PartialApplyError(
                f"Apply failed after writing {changed_count} of {len(to_change)} new "
                "signatures. The verified backup and apply journal were preserved. No "
                "automatic rollback was attempted. Inspect the journal, then restore "
                "explicitly with: --rollback --backup-dir "
                f"{backup} --old-key-env <OLD_KEY_VAR> --acknowledge-incomplete-apply. "
                "No key values were printed."
            ) from None
        try:
            _set_journal_entry(journal, record.relative_path + ".sig", "completed")
            _write_journal(journal_path, journal)
        except Exception:
            # The signature was replaced but recording it failed; this is still a
            # partial apply and must not be reported as a clean configuration error.
            raise PartialApplyError(
                f"Apply wrote {changed_count + 1} of {len(to_change)} signatures but could "
                "not update the apply journal. The verified backup and journal were "
                "preserved. No automatic rollback was attempted; inspect the journal and "
                "restore explicitly with --rollback."
            ) from None
        changed_count += 1

    try:
        journal["complete"] = True
        journal["status"] = "completed"
        _write_journal(journal_path, journal)
    except Exception:
        raise PartialApplyError(
            f"All {changed_count} signatures were written but the journal could not be marked "
            "complete. The verified backup and journal were preserved. No automatic rollback "
            "was attempted; inspect the journal and restore explicitly with --rollback."
        ) from None

    try:
        final = build_inventory(root, old_key, new_key, backup_dir=backup)
    except ResignError as exc:
        raise PartialApplyError(
            f"Post-apply verification could not run after writing {changed_count} of "
            f"{len(to_change)} new signatures ({exc}). The verified backup and journal were "
            "preserved. No automatic rollback was attempted; restore explicitly with "
            "--rollback."
        ) from None
    changed_paths = {record.relative_path for record in to_change}
    if final.has_blocking:
        raise PartialApplyError(
            f"Post-apply verification found blocking issues after writing {changed_count} of "
            f"{len(to_change)} new signatures. The verified backup and journal were preserved. "
            "No automatic rollback was attempted; restore explicitly with --rollback."
        )
    for record in final.entries:
        if record.relative_path in changed_paths and record.status != "valid_new":
            raise PartialApplyError(
                "Post-apply verification did not confirm a new signature after writing "
                f"{changed_count} of {len(to_change)} new signatures. The verified backup and "
                "journal were preserved. No automatic rollback was attempted; restore "
                "explicitly with --rollback."
            )

    manifest_warning = _write_optional_manifest(manifest_path, final, "apply")
    extra = [
        f"Signatures changed: {len(to_change)}",
        f"Already re-signed (skipped): {skipped}",
        f"Verified backup: {backup}",
        f"Apply journal: {journal_path}",
        "Post-apply verification passed.",
    ]
    if manifest_warning:
        extra.append(f"Report warning: {manifest_warning}")
    return ApplyResult(
        changed=len(to_change),
        skipped=skipped,
        backup_dir=backup,
        journal_path=journal_path,
        report=format_report(final, "apply", extra),
    )


# --------------------------------------------------------------------------- rollback


def _revalidate_backup_item(item: _RollbackItem, old_key: bytes) -> None:
    if not hmac.compare_digest(sha256_file(item.data_path), item.entry.sha256_data):
        raise PartialApplyError("A data file changed during rollback; no further signature was restored.")
    stored = _read_sig_text(item.backup_sig)
    if not hmac.compare_digest(stored, hmac_file(item.data_path, old_key)):
        raise PartialApplyError("A backup signature no longer verifies; no further signature was restored.")


def rollback(
    storage_root: Path,
    old_key_text: str,
    backup_dir: Path,
    *,
    acknowledge_incomplete: bool = False,
) -> RollbackResult:
    old_key = validate_key_text(old_key_text, "old")
    root = resolve_storage_root(storage_root)
    # F3: the same fail-closed inter-process lock protects rollback.
    with maintenance_lock(root):
        return _rollback_locked(root, old_key, backup_dir, acknowledge_incomplete)


def _rollback_locked(
    root: Path,
    old_key: bytes,
    backup_dir: Path,
    acknowledge_incomplete: bool,
) -> RollbackResult:
    sessions = sessions_root(root)
    backup = validate_backup_location(root, backup_dir)
    if not backup.exists() or not backup.is_dir():
        raise ConfigError("The backup directory does not exist.")

    journal = None
    journal_path = backup / APPLY_JOURNAL
    if journal_path.exists():
        journal = _load_journal(journal_path)
        if _journal_incomplete(journal) and not acknowledge_incomplete:
            raise ConfigError(_manual_recovery_message(backup))

    entries = _load_backup_manifest(backup)
    # F9: reject any unexpected file or directory anywhere in the backup.
    _validate_backup_tree(
        backup, {entry.relative_path for entry in entries}, allow_journal=True
    )
    items = _preflight_rollback(backup, sessions, entries, old_key)

    restored = 0
    for item in items:
        _revalidate_backup_item(item, old_key)
        stored = _read_sig_text(item.backup_sig)
        _atomic_write_signature(item.target_sig, stored, sessions)
        if not hmac.compare_digest(
            _read_sig_text(item.target_sig), hmac_file(item.data_path, old_key)
        ):
            raise PartialApplyError(
                "A restored signature did not verify. The verified backup was preserved; "
                "no automatic retry was attempted."
            )
        restored += 1

    extra = [
        f"Signatures restored and verified against the supplied old key: {restored}",
        "Rollback never opens a data file for writing.",
        # F13: do not imply that the whole tree is now in an old-key state.
        "Rollback rewrites only the signatures recorded in this backup. Any other "
        "signatures, including signatures that were already valid under the new key "
        "before rotation, are left untouched. This does not establish a universal "
        "old-key state.",
    ]
    if journal is not None and _journal_incomplete(journal):
        extra.append(
            "An incomplete apply journal was detected; rollback proceeded only because "
            "--acknowledge-incomplete-apply was supplied."
        )
    try:
        final = build_inventory(root, old_key)
    except ResignError as exc:
        raise PartialApplyError(
            f"Rollback restored {restored} signatures, but the verification report could not "
            f"be built ({exc}). The verified backup was preserved; no further signature was "
            "restored."
        ) from None
    return RollbackResult(
        restored=restored,
        report=format_report(
            final,
            "rollback",
            extra,
        ),
    )


# --------------------------------------------------------------------------- dry run / CLI


def dry_run(storage_root: Path, old_key_text: str, new_key_text: str | None = None) -> Inventory:
    old_key = validate_key_text(old_key_text, "old")
    new_key = validate_key_text(new_key_text, "new") if new_key_text is not None else None
    return build_inventory(resolve_storage_root(storage_root), old_key, new_key)


def _prompt_for_key(role: str) -> str:
    if not sys.stdin.isatty():
        raise KeyConfigurationError(
            f"No {role} key was supplied and no interactive terminal is available; "
            f"use --{role}-key-env <NAME>."
        )
    first = getpass.getpass(f"{role.capitalize()} INDEX_SIGNING_KEY (hidden): ")
    second = getpass.getpass(f"Re-enter {role} INDEX_SIGNING_KEY (hidden): ")
    # F10: compare_digest requires bytes-like input; str raises TypeError for non-ASCII.
    if not hmac.compare_digest(first.encode("utf-8"), second.encode("utf-8")):
        raise KeyConfigurationError("The two entered key values did not match.")
    return first


def _resolve_key(role: str, env_name: str | None, environ, fallback: str | None) -> str:
    if env_name:
        value = environ.get(env_name)
        if value is None or not str(value).strip():
            raise KeyConfigurationError(f"The environment variable {env_name} is not set.")
        return str(value)
    if fallback is not None:
        return fallback
    return _prompt_for_key(role)


def _resolve_optional_key(env_name: str | None, environ) -> str | None:
    if not env_name:
        return None
    return _resolve_key("new", env_name, environ, None)


def _build_parser():
    import argparse

    parser = argparse.ArgumentParser(
        prog="resign_index_artifacts.py",
        description=(
            "Local-only index signature inventory, re-signing and rollback tool. "
            "Dry run is the default and writes nothing."
        ),
        epilog=(
            "Safety rules:\n"
            "  * apply replaces only *.sig files, after a verified backup.\n"
            "  * rollback requires the explicitly supplied OLD key and restores only the\n"
            "    signatures recorded in that backup; it does not establish a universal\n"
            "    old-key state.\n"
            "  * stop the application server before apply/rollback. This tool does not\n"
            "    coordinate with a running server and takes a fail-closed local lock.\n"
            "  * symlinks, junctions and reparse points are refused.\n"
            "  * no network, database or object-store access is performed.\n\n"
            "Authenticity limitation:\n"
            f"  {AUTHENTICITY_LIMITATION}\n\n"
            "Backup guidance:\n"
            f"  {BACKUP_WARNING}\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="Re-sign existing artifact signatures")
    mode.add_argument(
        "--rollback", action="store_true", help="Restore original signatures from a verified backup"
    )
    parser.add_argument("--backup-dir", help="Backup directory (required with --apply/--rollback)")
    parser.add_argument("--manifest", help="Write a JSON report outside the sessions directory")
    parser.add_argument(
        "--old-key-env",
        help="Environment variable holding the OLD key (required for --rollback; optional otherwise)",
    )
    parser.add_argument(
        "--new-key-env", help="Environment variable holding the NEW key (apply; optional dry-run)"
    )
    parser.add_argument(
        "--acknowledge-incomplete-apply",
        action="store_true",
        help="Allow an explicit rollback after an incomplete apply journal is detected",
    )
    return parser


def main(argv: list[str] | None = None, *, environ=None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    env = os.environ if environ is None else environ

    if args.acknowledge_incomplete_apply and not args.rollback:
        parser.error("--acknowledge-incomplete-apply requires --rollback")
    if (args.apply or args.rollback) and not args.backup_dir:
        parser.error("--backup-dir is required with --apply or --rollback")
    if args.manifest and args.rollback:
        parser.error("--manifest is not supported with --rollback")

    try:
        from app.config import get_settings

        settings = get_settings()
        if settings.storage_backend != "local":
            raise ConfigError("This tool is local-only; STORAGE_BACKEND is not 'local'.")
        storage_root = settings.storage_path

        if args.apply:
            old_text = _resolve_key(
                "old", args.old_key_env, env, fallback=settings.index_signing_key
            )
            new_text = _resolve_key("new", args.new_key_env, env, fallback=None)
            result = apply_rotation(
                storage_root,
                old_text,
                new_text,
                Path(args.backup_dir),
                manifest_path=Path(args.manifest) if args.manifest else None,
            )
            print(result.report)
            return 0

        if args.rollback:
            old_text = _resolve_key("old", args.old_key_env, env, fallback=None)
            result = rollback(
                storage_root,
                old_text,
                Path(args.backup_dir),
                acknowledge_incomplete=args.acknowledge_incomplete_apply,
            )
            print(result.report)
            return 0

        old_text = _resolve_key("old", args.old_key_env, env, fallback=settings.index_signing_key)
        new_text = _resolve_optional_key(args.new_key_env, env)
        inventory = dry_run(storage_root, old_text, new_text)
        if args.manifest:
            write_manifest(Path(args.manifest), inventory, "dry-run")
        print(
            format_report(
                inventory,
                "dry-run",
                ["Dry run: no files were modified."],
            )
        )
        return 0 if not inventory.has_blocking else 2
    except ResignError as exc:
        print(str(exc), file=sys.stderr)
        return exc.exit_code
    except OSError as exc:
        # F11: never let an unexpected local I/O error escape as a traceback.
        message = getattr(exc, "strerror", None) or type(exc).__name__
        print(f"Local I/O error: {message}", file=sys.stderr)
        return 2
    except Exception as exc:
        # F11: keep exit codes documented and never print key material.
        print(
            f"Unexpected error ({type(exc).__name__}); the tool stopped without printing "
            "key material.",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
