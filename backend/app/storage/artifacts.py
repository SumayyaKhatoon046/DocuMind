"""Artifact storage behind the existing document service.

The local backend is a no-op adapter: Phase 1-3 files already live under the session folder.
The R2 backend mirrors those files into object storage, so production can run on an
ephemeral disk. Local files are a cache, never the source of truth.
"""
import json
import logging
from pathlib import Path
from typing import Protocol

from app.config import Settings, get_settings
from app.errors import AppError
from app.security.integrity import sig_path
from app.services.paths import chunks_path, index_path, registry_path, upload_path
from app.storage.keys import object_key, session_object_key
from app.storage.r2 import ObjectNotFound, ObjectStoreError, R2Client

logger = logging.getLogger("documind")

SESSION_ARTIFACTS = ("documents.json", "chunks.json", "index.faiss")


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
        return None

    def snapshot_session(self, session_id: str, user_id: str | None) -> dict[str, bytes]:
        return {}

    def restore_session(
        self, session_id: str, user_id: str | None, snapshot: dict[str, bytes]
    ) -> None:
        return None

    def restore_document(
        self, session_id: str, user_id: str | None, document_id: str, file_type: str, data: bytes
    ) -> None:
        return None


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

    def ensure_session(self, session_id: str, user_id: str | None) -> None:
        if not user_id:
            raise AppError(401, "AUTH_REQUIRED", "Sign in to continue.")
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
            docs = json.loads(self._read_verified(registry))["documents"]
        except (ValueError, KeyError, TypeError):
            return
        for doc in docs:
            document_id = doc.get("document_id")
            file_type = doc.get("file_type")
            if not document_id or file_type not in ("pdf", "docx"):
                continue
            key = object_key(user_id, document_id, f"upload.{file_type}")
            try:
                data = self._client.get(key)
            except ObjectNotFound:
                continue
            self._put_local(upload_path(session_id, document_id, file_type), data)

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
        snapshot: dict[str, bytes] = {}
        for name in SESSION_ARTIFACTS:
            path = self._paths(session_id, name)[1]
            for label, source in ((name, path), (name + ".sig", sig_path(path))):
                if source.exists():
                    snapshot[label] = source.read_bytes()
        return snapshot

    def restore_session(
        self, session_id: str, user_id: str | None, snapshot: dict[str, bytes]
    ) -> None:
        if not user_id:
            return
        for label, data in snapshot.items():
            name = label.replace(".sig", "") if label.endswith(".sig") else label
            path = self._paths(session_id, name)[1]
            target = sig_path(path) if label.endswith(".sig") else path
            self._put_local(target, data)
            self._client.put(self._session_key(user_id, session_id, label), data)

    def restore_document(
        self, session_id: str, user_id: str | None, document_id: str, file_type: str, data: bytes
    ) -> None:
        if not user_id:
            return
        path = upload_path(session_id, document_id, file_type)
        self._put_local(path, data)
        self._client.put(object_key(user_id, document_id, f"upload.{file_type}"), data)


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


__all__ = ["ArtifactStore", "LocalArtifactStore", "R2ArtifactStore", "ObjectStoreError", "build_artifact_store", "get_artifact_store"]
