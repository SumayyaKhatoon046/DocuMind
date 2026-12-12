"""Artifact storage behind the existing document service.

The local backend is a no-op adapter: Phase 1-3 files already live under the session folder.
The R2 backend mirrors those files into object storage, so production can run on an
ephemeral disk. Local files are a cache, never the source of truth.

Deletion needs a stronger contract than the normal mirroring writes above. ``prepare_deletion``
takes an exact snapshot from the authoritative store (R2 in production, never the local
cache) inside the exclusive deletion barrier and reconciles the cache to it. ``restore_deletion``
then writes that exact key set back, removing keys that did not exist, and verifies the result
by reading both the authoritative store and the cache back and comparing SHA-256 digests.
``verify_deletion`` checks either that exact restored state (compensation) or the post-delete
state (upload absent, local and durable session artifacts agreeing) before the database row is
removed.
"""
import hashlib
import hmac
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from app.config import Settings, get_settings
from app.errors import AppError
from app.security.audit import audit_event
from app.security.integrity import compute_signature, sig_path
from app.security.signed_io import read_signed
from app.services.paths import chunks_path, index_path, registry_path, upload_path
from app.storage.keys import object_key, session_object_key
from app.storage.r2 import ObjectNotFound, ObjectStoreError, R2Client

logger = logging.getLogger("documind")

SESSION_ARTIFACTS = ("documents.json", "chunks.json", "index.faiss")
# Every session artifact, including its signature. Restore uses the full list so a key
# that did not exist before deletion is removed rather than left behind.
SESSION_ARTIFACT_LABELS = tuple(
    label for name in SESSION_ARTIFACTS for label in (name, name + ".sig")
)


def _artifact_path(session_id: str, label: str) -> Path:
    """Map a snapshot label (``name`` or ``name.sig``) to its local path."""
    signed = label.endswith(".sig")
    name = label[:-4] if signed else label
    if name == "documents.json":
        path = registry_path(session_id)
    elif name == "chunks.json":
        path = chunks_path(session_id)
    elif name == "index.faiss":
        path = index_path(session_id)
    else:
        raise ValueError(f"unknown session artifact: {label!r}")
    return sig_path(path) if signed else path


class ArtifactConsistencyError(Exception):
    """Artifacts did not match the exact expected state. Never contains file contents."""


@dataclass(frozen=True)
class ArtifactSnapshot:
    """Exact pre-deletion artifact state taken from the authoritative store.

    ``session`` maps each known session label (``name`` or ``name.sig``) to its bytes. A label
    absent from ``session`` did not exist before deletion, so a restore must remove it rather
    than leave a newer file behind. ``upload``/``upload_present`` describe the one upload key
    that the deletion will remove.
    """

    session: dict[str, bytes]
    upload: bytes | None
    upload_present: bool


def _digest(data: bytes | None) -> str | None:
    """SHA-256 of an artifact, or None when it is absent."""
    return None if data is None else hashlib.sha256(data).hexdigest()


def _require_user(user_id: str | None) -> str:
    if not user_id:
        raise AppError(401, "AUTH_REQUIRED", "Sign in to continue.")
    return user_id


def _verify_signed_bytes(label: str, data: bytes, signature: bytes | None) -> None:
    """Verify a durable artifact against its stored signature without writing anything."""
    if signature is None:
        raise ArtifactConsistencyError(f"the signature for {label} is missing")
    expected = compute_signature(data).encode("utf-8")
    if not hmac.compare_digest(expected, signature.strip()):
        raise ArtifactConsistencyError(f"the signature for {label} is invalid")


def _parse_registry(data: bytes, session_id: str) -> list:
    from app.schemas import DocumentOut

    try:
        payload = json.loads(data)
        if not isinstance(payload, dict) or payload.get("session_id") != session_id:
            raise ValueError("registry belongs to another session")
        return [DocumentOut.model_validate(item) for item in payload["documents"]]
    except (ValueError, KeyError, TypeError):
        raise ArtifactConsistencyError("the document registry could not be parsed") from None


def _validate_registry_entry(
    data: bytes,
    session_id: str,
    document_id: str,
    db_file_type: str,
    db_object_key: str,
    user_id: str | None,
) -> None:
    docs = _parse_registry(data, session_id)
    doc = next((item for item in docs if item.document_id == document_id), None)
    if doc is None:
        raise ArtifactConsistencyError("the document is missing from the registry")
    if doc.file_type != db_file_type:
        raise ArtifactConsistencyError("the registry and database disagree about the file type")
    if user_id is not None:
        expected = object_key(user_id, document_id, f"upload.{db_file_type}")
        if db_object_key != expected:
            raise ArtifactConsistencyError("the database object key does not match the document")


def _validate_index_pair(session_id: str, chunks_data: bytes, index_data: bytes) -> None:
    """Check the signed chunks metadata and FAISS index agree, entirely in memory."""
    import faiss
    import numpy as np

    from app.rag.vector_store import STORE_VERSION, ChunkFile

    try:
        meta = ChunkFile.model_validate(json.loads(chunks_data))
        index = faiss.deserialize_index(np.frombuffer(index_data, dtype=np.uint8))
    except Exception:
        raise ArtifactConsistencyError("the saved index files could not be parsed") from None
    if meta.version != STORE_VERSION or meta.session_id != session_id:
        raise ArtifactConsistencyError("the saved index belongs to a different session or version")
    ids = [chunk.vector_id for chunk in meta.chunks]
    if index.d != meta.dimension or index.ntotal != len(ids) or len(set(ids)) != len(ids):
        raise ArtifactConsistencyError("the saved index and metadata do not match")


class ArtifactStore(Protocol):
    def ensure_session(self, session_id: str, user_id: str | None) -> None: ...

    def persist_session(self, session_id: str, user_id: str | None) -> None: ...

    def persist_document(
        self, session_id: str, user_id: str | None, document_id: str, file_type: str
    ) -> None: ...

    def delete_document(
        self, session_id: str, user_id: str | None, document_id: str, file_type: str
    ) -> None: ...

    def snapshot_session(self, session_id: str, user_id: str | None) -> dict[str, bytes]: ...

    def restore_session(
        self, session_id: str, user_id: str | None, snapshot: dict[str, bytes]
    ) -> None: ...

    def restore_document(
        self, session_id: str, user_id: str | None, document_id: str, file_type: str, data: bytes
    ) -> None: ...

    def prepare_deletion(
        self, session_id: str, user_id: str | None, document_id: str, file_type: str
    ) -> ArtifactSnapshot: ...

    def restore_deletion(
        self,
        session_id: str,
        user_id: str | None,
        document_id: str,
        file_type: str,
        snapshot: ArtifactSnapshot,
    ) -> None: ...

    def verify_deletion(
        self,
        session_id: str,
        user_id: str | None,
        document_id: str,
        file_type: str,
        snapshot: ArtifactSnapshot | None = None,
    ) -> None: ...

    def validate_deletion_target(
        self,
        session_id: str,
        user_id: str | None,
        document_id: str,
        db_file_type: str,
        db_object_key: str,
    ) -> None: ...


class LocalArtifactStore:
    """Development adapter: files stay in the existing session folders."""

    def ensure_session(self, session_id: str, user_id: str | None) -> None:
        return None

    def persist_session(self, session_id: str, user_id: str | None) -> None:
        return None

    def persist_document(
        self, session_id: str, user_id: str | None, document_id: str, file_type: str
    ) -> None:
        return None

    def delete_document(
        self, session_id: str, user_id: str | None, document_id: str, file_type: str
    ) -> None:
        upload_path(session_id, document_id, file_type).unlink(missing_ok=True)

    def snapshot_session(self, session_id: str, user_id: str | None) -> dict[str, bytes]:
        snapshot: dict[str, bytes] = {}
        for label in SESSION_ARTIFACT_LABELS:
            path = _artifact_path(session_id, label)
            if path.exists():
                snapshot[label] = path.read_bytes()
        return snapshot

    def restore_session(
        self, session_id: str, user_id: str | None, snapshot: dict[str, bytes]
    ) -> None:
        # Restore the exact pre-deletion key set: write what existed, remove what did not.
        for label in SESSION_ARTIFACT_LABELS:
            path = _artifact_path(session_id, label)
            data = snapshot.get(label)
            if data is None:
                path.unlink(missing_ok=True)
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)

    def restore_document(
        self, session_id: str, user_id: str | None, document_id: str, file_type: str, data: bytes
    ) -> None:
        path = upload_path(session_id, document_id, file_type)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    # ------------------------------------------------------------------ deletion snapshot
    def prepare_deletion(
        self, session_id: str, user_id: str | None, document_id: str, file_type: str
    ) -> ArtifactSnapshot:
        # In local mode the session folder is the authoritative store.
        session: dict[str, bytes] = {}
        for label in SESSION_ARTIFACT_LABELS:
            path = _artifact_path(session_id, label)
            if path.exists():
                session[label] = path.read_bytes()
        upload = upload_path(session_id, document_id, file_type)
        upload_present = upload.exists()
        return ArtifactSnapshot(
            session=session,
            upload=upload.read_bytes() if upload_present else None,
            upload_present=upload_present,
        )

    def restore_deletion(
        self,
        session_id: str,
        user_id: str | None,
        document_id: str,
        file_type: str,
        snapshot: ArtifactSnapshot,
    ) -> None:
        for label in SESSION_ARTIFACT_LABELS:
            path = _artifact_path(session_id, label)
            data = snapshot.session.get(label)
            if data is None:
                path.unlink(missing_ok=True)
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)

        upload = upload_path(session_id, document_id, file_type)
        if snapshot.upload_present:
            if snapshot.upload is None:
                raise ArtifactConsistencyError("snapshot says the upload exists but has no bytes")
            upload.parent.mkdir(parents=True, exist_ok=True)
            upload.write_bytes(snapshot.upload)
        else:
            upload.unlink(missing_ok=True)

        self.verify_deletion(session_id, user_id, document_id, file_type, snapshot)

    def verify_deletion(
        self,
        session_id: str,
        user_id: str | None,
        document_id: str,
        file_type: str,
        snapshot: ArtifactSnapshot | None = None,
    ) -> None:
        upload = upload_path(session_id, document_id, file_type)
        if snapshot is None:
            # Post-delete state: only the upload must be gone. Session artifacts remain
            # because they also hold the other documents in this session.
            if upload.exists():
                raise ArtifactConsistencyError("the upload still exists after deletion")
            return

        for label in SESSION_ARTIFACT_LABELS:
            path = _artifact_path(session_id, label)
            actual = path.read_bytes() if path.exists() else None
            expected = snapshot.session.get(label)
            if _digest(actual) != _digest(expected):
                raise ArtifactConsistencyError(f"local artifact {label} does not match the snapshot")

        actual_upload = upload.read_bytes() if upload.exists() else None
        expected_upload = snapshot.upload if snapshot.upload_present else None
        if _digest(actual_upload) != _digest(expected_upload):
            raise ArtifactConsistencyError("local upload does not match the snapshot")

    # ------------------------------------------------------------------ deletion preflight
    def validate_deletion_target(
        self,
        session_id: str,
        user_id: str | None,
        document_id: str,
        db_file_type: str,
        db_object_key: str,
    ) -> None:
        """Read-only preflight. In local mode the session folder is authoritative."""
        registry = registry_path(session_id)
        if not registry.exists():
            raise ArtifactConsistencyError("the document registry is missing")
        try:
            registry_data = read_signed(registry)
        except AppError:
            raise ArtifactConsistencyError(
                "the document registry failed its signature check"
            ) from None
        _validate_registry_entry(
            registry_data, session_id, document_id, db_file_type, db_object_key, user_id
        )

        chunks, index = chunks_path(session_id), index_path(session_id)
        if chunks.exists() != index.exists():
            raise ArtifactConsistencyError("only one of the saved index files exists")
        if chunks.exists():
            try:
                chunks_data = read_signed(chunks)
                index_data = read_signed(index)
            except AppError:
                raise ArtifactConsistencyError(
                    "the saved index failed its signature check"
                ) from None
            _validate_index_pair(session_id, chunks_data, index_data)

        if not upload_path(session_id, document_id, db_file_type).exists():
            logger.warning("DOCUMENT_DELETE_UPLOAD_MISSING (repairable): continuing.")
            audit_event(
                "document_delete_upload_missing",
                "skipped",
                actor_id=user_id,
                session_id=session_id,
                reason="upload_missing_repairable",
                document_id=document_id,
            )


class R2ArtifactStore:
    """Mirror all session artifacts to R2. The local folder is a disposable cache."""

    def __init__(self, settings: Settings | None = None, client: R2Client | None = None):
        settings = settings or get_settings()
        self._settings = settings
        self._client = client or R2Client(settings)
        self._client.require_configured()

    @staticmethod
    def _paths(session_id: str, name: str) -> tuple[str, Path]:
        return {
            "documents.json": ("registry", registry_path(session_id)),
            "chunks.json": ("chunks", chunks_path(session_id)),
            "index.faiss": ("index", index_path(session_id)),
        }[name]

    def _session_key(self, user_id: str, session_id: str, name: str) -> str:
        return session_object_key(user_id, session_id, name)

    def _put_local(self, path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def _get_durable(self, key: str) -> bytes | None:
        """Read one object from R2. Returns None only when it genuinely does not exist."""
        try:
            return self._client.get(key)
        except ObjectNotFound:
            return None

    def _apply_snapshot_to_local(
        self,
        session_id: str,
        session: dict[str, bytes],
        document_id: str,
        file_type: str,
        upload: bytes | None,
    ) -> None:
        """Make the disposable cache exactly match a durable snapshot."""
        for label in SESSION_ARTIFACT_LABELS:
            path = _artifact_path(session_id, label)
            data = session.get(label)
            if data is None:
                path.unlink(missing_ok=True)
            else:
                self._put_local(path, data)

        upload_path_ = upload_path(session_id, document_id, file_type)
        if upload is None:
            upload_path_.unlink(missing_ok=True)
        else:
            self._put_local(upload_path_, upload)

    def _local_session_valid(self, session_id: str) -> list[dict] | None:
        """Return parsed registry docs if local signed artifacts and uploads are already valid."""
        registry = registry_path(session_id)
        if not registry.exists() or not sig_path(registry).exists():
            return None
        try:
            docs = json.loads(self._read_verified(registry))["documents"]
            cpath, ipath = chunks_path(session_id), index_path(session_id)
            if cpath.exists() or ipath.exists():
                if not (cpath.exists() and ipath.exists()):
                    return None
                self._read_verified(cpath)
                self._read_verified(ipath)
        except (AppError, ValueError, KeyError, TypeError):
            return None
        for doc in docs:
            document_id = doc.get("document_id")
            file_type = doc.get("file_type")
            size_bytes = doc.get("size_bytes")
            if not document_id or file_type not in ("pdf", "docx"):
                continue
            upath = upload_path(session_id, document_id, file_type)
            if not upath.exists():
                return None
            if isinstance(size_bytes, int) and upath.stat().st_size != size_bytes:
                return None
        return docs

    def ensure_session(self, session_id: str, user_id: str | None) -> None:
        if not user_id:
            raise AppError(401, "AUTH_REQUIRED", "Sign in to continue.")
        if self._local_session_valid(session_id) is not None:
            return
        for name in SESSION_ARTIFACTS:
            path = getattr(self, "_paths")(session_id, name)[1]
            for artifact in (name, name + ".sig"):
                key = self._session_key(user_id, session_id, artifact)
                try:
                    data = self._client.get(key)
                except ObjectNotFound:
                    continue
                self._put_local(path if artifact == name else sig_path(path), data)

        registry = registry_path(session_id)
        if not registry.exists():
            return
        try:
            payload = json.loads(self._read_verified(registry))
        except (ValueError, KeyError, TypeError):
            return
        # Session binding, mirroring _parse_registry: a validly-signed registry from
        # another session transplanted under this session's durable keys is rejected
        # here instead of hydrating this session's cache with foreign documents.
        if not isinstance(payload, dict) or payload.get("session_id") != session_id:
            raise AppError(
                500,
                "INDEX_INTEGRITY_FAILED",
                "Your saved document list could not be read. Please delete and re-upload your documents.",
            )
        try:
            docs = payload["documents"]
        except (KeyError, TypeError):
            return
        for doc in docs:
            document_id = doc.get("document_id")
            file_type = doc.get("file_type")
            if not document_id or file_type not in ("pdf", "docx"):
                continue
            local_upload = upload_path(session_id, document_id, file_type)
            # Redundant-download avoidance (Task 7): uploads are immutable per document
            # ID and the just-verified registry records their exact size, so a local
            # file with that size is the same object -- do not download it again.
            size_bytes = doc.get("size_bytes")
            if (
                isinstance(size_bytes, int)
                and local_upload.exists()
                and local_upload.stat().st_size == size_bytes
            ):
                continue
            key = object_key(user_id, document_id, f"upload.{file_type}")
            try:
                data = self._client.get(key)
            except ObjectNotFound:
                continue
            self._put_local(local_upload, data)

    @staticmethod
    def _read_verified(path: Path) -> bytes:
        from app.security.signed_io import read_signed

        return read_signed(path)

    def persist_session(self, session_id: str, user_id: str | None) -> None:
        if not user_id:
            raise AppError(401, "AUTH_REQUIRED", "Sign in to continue.")
        for name in SESSION_ARTIFACTS:
            path = self._paths(session_id, name)[1]
            for artifact, source in ((name, path), (name + ".sig", sig_path(path))):
                if not source.exists():
                    continue
                self._client.put(self._session_key(user_id, session_id, artifact), source.read_bytes())

    def persist_document(
        self, session_id: str, user_id: str | None, document_id: str, file_type: str
    ) -> None:
        if not user_id:
            raise AppError(401, "AUTH_REQUIRED", "Sign in to continue.")
        path = upload_path(session_id, document_id, file_type)
        self._client.put(object_key(user_id, document_id, f"upload.{file_type}"), path.read_bytes())

    def delete_document(
        self, session_id: str, user_id: str | None, document_id: str, file_type: str
    ) -> None:
        if not user_id:
            raise AppError(401, "AUTH_REQUIRED", "Sign in to continue.")
        self._client.delete(object_key(user_id, document_id, f"upload.{file_type}"))

    def snapshot_session(self, session_id: str, user_id: str | None) -> dict[str, bytes]:
        """Legacy session-only view, now read from durable R2 rather than the local cache."""
        user_id = _require_user(user_id)
        snapshot: dict[str, bytes] = {}
        for label in SESSION_ARTIFACT_LABELS:
            data = self._get_durable(self._session_key(user_id, session_id, label))
            if data is not None:
                snapshot[label] = data
        return snapshot

    def restore_session(
        self, session_id: str, user_id: str | None, snapshot: dict[str, bytes]
    ) -> None:
        """Legacy session-only exact restore (no upload). Deletion uses restore_deletion()."""
        if not user_id:
            return
        for label in SESSION_ARTIFACT_LABELS:
            data = snapshot.get(label)
            key = self._session_key(user_id, session_id, label)
            if data is None:
                self._client.delete(key)
                _artifact_path(session_id, label).unlink(missing_ok=True)
            else:
                self._client.put(key, data)
                self._put_local(_artifact_path(session_id, label), data)

    def restore_document(
        self, session_id: str, user_id: str | None, document_id: str, file_type: str, data: bytes
    ) -> None:
        if not user_id:
            return
        path = upload_path(session_id, document_id, file_type)
        self._put_local(path, data)
        self._client.put(object_key(user_id, document_id, f"upload.{file_type}"), data)

    # ------------------------------------------------------------------ deletion snapshot
    def prepare_deletion(
        self, session_id: str, user_id: str | None, document_id: str, file_type: str
    ) -> ArtifactSnapshot:
        # R2 is authoritative: never snapshot the local cache, which may be cold or stale.
        # Every read happens before the caller mutates anything; a non-404 failure aborts the
        # deletion with the store, database and cache untouched.
        user_id = _require_user(user_id)
        session: dict[str, bytes] = {}
        for label in SESSION_ARTIFACT_LABELS:
            data = self._get_durable(self._session_key(user_id, session_id, label))
            if data is not None:
                session[label] = data

        upload = self._get_durable(object_key(user_id, document_id, f"upload.{file_type}"))
        # Hydrate/trim the cache so the document service operates on durable state even
        # after a restart. This is still before any authoritative mutation.
        self._apply_snapshot_to_local(session_id, session, document_id, file_type, upload)
        return ArtifactSnapshot(
            session=session,
            upload=upload,
            upload_present=upload is not None,
        )

    def restore_deletion(
        self,
        session_id: str,
        user_id: str | None,
        document_id: str,
        file_type: str,
        snapshot: ArtifactSnapshot,
    ) -> None:
        user_id = _require_user(user_id)
        # Restore the exact key set over the known application universe: write what existed,
        # delete what did not. R2 DELETE is idempotent, so a missing key is already correct.
        for label in SESSION_ARTIFACT_LABELS:
            key = self._session_key(user_id, session_id, label)
            data = snapshot.session.get(label)
            if data is None:
                self._client.delete(key)
            else:
                self._client.put(key, data)

        upload_key = object_key(user_id, document_id, f"upload.{file_type}")
        if snapshot.upload_present:
            if snapshot.upload is None:
                raise ArtifactConsistencyError("snapshot says the upload exists but has no bytes")
            self._client.put(upload_key, snapshot.upload)
        else:
            self._client.delete(upload_key)

        self._apply_snapshot_to_local(
            session_id,
            snapshot.session,
            document_id,
            file_type,
            snapshot.upload if snapshot.upload_present else None,
        )
        # Read everything back and compare digests before reporting that compensation worked.
        self.verify_deletion(session_id, user_id, document_id, file_type, snapshot)

    def verify_deletion(
        self,
        session_id: str,
        user_id: str | None,
        document_id: str,
        file_type: str,
        snapshot: ArtifactSnapshot | None = None,
    ) -> None:
        user_id = _require_user(user_id)
        upload_key = object_key(user_id, document_id, f"upload.{file_type}")
        upload = upload_path(session_id, document_id, file_type)

        if snapshot is None:
            # Post-delete state: local and durable session artifacts must agree, and the
            # upload must be gone from both stores.
            if self._get_durable(upload_key) is not None or upload.exists():
                raise ArtifactConsistencyError("the upload still exists after deletion")
            for label in SESSION_ARTIFACT_LABELS:
                durable = self._get_durable(self._session_key(user_id, session_id, label))
                path = _artifact_path(session_id, label)
                cached = path.read_bytes() if path.exists() else None
                if _digest(durable) != _digest(cached):
                    raise ArtifactConsistencyError(
                        f"durable and cached artifact {label} disagree after deletion"
                    )
            return

        for label in SESSION_ARTIFACT_LABELS:
            expected = snapshot.session.get(label)
            durable = self._get_durable(self._session_key(user_id, session_id, label))
            path = _artifact_path(session_id, label)
            cached = path.read_bytes() if path.exists() else None
            if _digest(durable) != _digest(expected):
                raise ArtifactConsistencyError(f"durable artifact {label} does not match the snapshot")
            if _digest(cached) != _digest(expected):
                raise ArtifactConsistencyError(f"cached artifact {label} does not match the snapshot")

        expected_upload = snapshot.upload if snapshot.upload_present else None
        actual_durable_upload = self._get_durable(upload_key)
        actual_cached_upload = upload.read_bytes() if upload.exists() else None
        if _digest(actual_durable_upload) != _digest(expected_upload):
            raise ArtifactConsistencyError("durable upload does not match the snapshot")
        if _digest(actual_cached_upload) != _digest(expected_upload):
            raise ArtifactConsistencyError("cached upload does not match the snapshot")

    # ------------------------------------------------------------------ deletion preflight
    def validate_deletion_target(
        self,
        session_id: str,
        user_id: str | None,
        document_id: str,
        db_file_type: str,
        db_object_key: str,
    ) -> None:
        """Read-only preflight against durable R2. Never touches the local cache."""
        user_id = _require_user(user_id)
        registry_data = self._get_durable(
            self._session_key(user_id, session_id, "documents.json")
        )
        registry_sig = self._get_durable(
            self._session_key(user_id, session_id, "documents.json.sig")
        )
        if registry_data is None:
            raise ArtifactConsistencyError("the durable document registry is missing")
        _verify_signed_bytes("documents.json", registry_data, registry_sig)
        _validate_registry_entry(
            registry_data, session_id, document_id, db_file_type, db_object_key, user_id
        )

        chunks_data = self._get_durable(self._session_key(user_id, session_id, "chunks.json"))
        chunks_sig = self._get_durable(
            self._session_key(user_id, session_id, "chunks.json.sig")
        )
        index_data = self._get_durable(self._session_key(user_id, session_id, "index.faiss"))
        index_sig = self._get_durable(
            self._session_key(user_id, session_id, "index.faiss.sig")
        )
        if (chunks_data is None) != (index_data is None):
            raise ArtifactConsistencyError("only one of the durable index files exists")
        if chunks_data is not None and index_data is not None:
            _verify_signed_bytes("chunks.json", chunks_data, chunks_sig)
            _verify_signed_bytes("index.faiss", index_data, index_sig)
            _validate_index_pair(session_id, chunks_data, index_data)

        upload_key = object_key(user_id, document_id, f"upload.{db_file_type}")
        if self._get_durable(upload_key) is None:
            logger.warning("DOCUMENT_DELETE_UPLOAD_MISSING (repairable): continuing.")
            audit_event(
                "document_delete_upload_missing",
                "skipped",
                actor_id=user_id,
                session_id=session_id,
                reason="upload_missing_repairable",
                document_id=document_id,
            )


def build_artifact_store(settings: Settings | None = None) -> ArtifactStore:
    settings = settings or get_settings()
    if settings.storage_backend == "local":
        # Approved free-tier mode: the disk is temporary, so this is only safe for disposable
        # document data. The operator must opt in explicitly with STORAGE_BACKEND=local; there
        # is no silent fallback. Startup logs a warning describing the data-loss behaviour.
        return LocalArtifactStore()
    if settings.storage_backend == "r2":
        return R2ArtifactStore(settings)
    raise AppError(503, "STORAGE_BACKEND_INVALID", "Unsupported STORAGE_BACKEND.")


async def get_artifact_store(request) -> ArtifactStore:
    store = getattr(request.app.state, "artifact_store", None)
    if store is None:
        store = build_artifact_store()
        request.app.state.artifact_store = store
    return store


__all__ = [
    "ArtifactConsistencyError",
    "ArtifactSnapshot",
    "ArtifactStore",
    "LocalArtifactStore",
    "R2ArtifactStore",
    "ObjectStoreError",
    "build_artifact_store",
    "get_artifact_store",
]
