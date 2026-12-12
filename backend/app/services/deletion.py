"""Consistent document deletion across the database, object store and local cache.

Ordering and compensation:
  1. take the exclusive per-scope deletion barrier (waiting for in-flight activity);
  2. re-read ownership inside the barrier and take a durable artifact snapshot;
  3. remove the document locally and mirror that state to the object store;
  4. verify local/durable parity and that the upload is absent;
  5. delete the ownership row LAST (the database is authoritative).

The snapshot is read from the authoritative store (durable R2 in production, the session
folder in local mode) and the local cache is reconciled to it before anything is mutated.
That makes a cold cache safe to delete from and guarantees compensation cannot resurrect a
stale cache over newer durable state.

Any failure before step 5 restores the exact pre-deletion key set and verifies it by reading
both stores back. If that compensation cannot be verified, the scope is marked BROKEN and
fails closed with 503 SCOPE_INCONSISTENT. A failure of the database delete itself must never
restore artifacts: the DELETE may already have committed, and restoring would resurrect the
deleted text; such a scope is marked BROKEN.

The artifact mutation runs as a tracked executor worker, and the database DELETE runs in a
shielded task. Cancelling the request does not stop either thread/task: the deletion waits
for the real worker completion before compensating or releasing the barrier, and the DB
outcome is confirmed with a bounded ``SELECT ... FOR UPDATE`` before the barrier can become
usable again. Cancellation or an unresolvable outcome marks the scope BROKEN first.

``BROKEN`` is process-local and is lost on restart; a restart is the only recovery. The
gate and the worker registry are in-memory, so this is safe only for the single-worker
deployment (``--workers 1``). Shutdown drains tracked workers for a bounded time
(``WORKER_SHUTDOWN_TIMEOUT_SECONDS``) and reports a timeout instead of silently abandoning
them. Never claim full crash consistency, multi-worker safety or production readiness.
"""
import asyncio
import logging

from app.config import get_settings
from app.errors import AppError
from app.rag import vector_store
from app.services import documents as document_service
from app.services.document_repo import DocumentRepository
from app.services.locks import (
    ScopeGate,
    acquire_scope_gate,
    release_scope_gate,
    session_lock,
)
from app.services.paths import (
    chunks_path,
    index_path,
    parse_document_id,
    registry_path,
    upload_path,
)
from app.security.audit import audit_event
from app.services.workers import WorkerContext, start_tracked_thread
from app.storage.artifacts import ArtifactConsistencyError, ArtifactStore

logger = logging.getLogger("documind")

# Poll interval for the non-blocking deletion acquisition. Short enough to be responsive,
# long enough not to spin a CPU while a chat finishes a Gemini call.
_POLL_SECONDS = 0.01


def _not_found() -> AppError:
    return AppError(404, "DOCUMENT_NOT_FOUND", "Document not found.")


def _document_busy() -> AppError:
    return AppError(
        409,
        "DOCUMENT_BUSY",
        "This document is being updated. Please try again in a moment.",
    )


def _scope_inconsistent() -> AppError:
    return AppError(
        503,
        "SCOPE_INCONSISTENT",
        "This session's documents need repair. Restart the server or contact support.",
    )


def _log_db_task_outcome(task: asyncio.Future) -> None:
    """Consume a shielded DB task's result after the request is gone (no 'never retrieved')."""
    if task.cancelled():
        logger.warning("DOCUMENT_DELETE_DB_TASK_CANCELLED")
        return
    exc = task.exception()
    if exc is not None:
        logger.error("DOCUMENT_DELETE_DB_TASK_FAILED", exc_info=exc)


def _verify_deleted(
    session_id: str,
    document_id: str,
    removed_vector_ids: set[int],
    gate: ScopeGate,
    *,
    after_db: bool,
) -> None:
    """Registry + vector absence check. A failure always fails closed.

    After the authoritative row is gone the pre-deletion state cannot be restored, so the
    scope is marked BROKEN. Before the DB delete the caller still compensates: if that
    restore verifies against the pre-deletion snapshot, the scope is provably back to its
    prior state and may stay usable, so it is NOT marked broken here.
    """
    try:
        document_service.verify_document_absent(session_id, document_id)
        vector_store.assert_document_absent(session_id, document_id, removed_vector_ids)
    except Exception:
        logger.exception(
            "DOCUMENT_DELETE_POST_DB_VERIFY_FAILED"
            if after_db
            else "DOCUMENT_DELETE_ARTIFACT_VERIFY_FAILED"
        )
        if after_db:
            gate.mark_broken()
        raise _scope_inconsistent() from None


async def _confirm_absent(
    repository: DocumentRepository,
    session_id: str,
    document_id: str,
    user_id: str | None,
) -> bool:
    """True only when the ownership row is provably gone.

    Any failure (timeout, connection loss, cancellation) is "not proven absent". The
    caller then marks the scope BROKEN instead of releasing a usable barrier.
    """
    try:
        record = await repository.confirm_row(
            session_id,
            document_id,
            user_id,
            lock_timeout_seconds=get_settings().delete_db_confirm_timeout_seconds,
        )
    except Exception:
        logger.exception("DOCUMENT_DELETE_CONFIRM_FAILED")
        return False
    return record is None


async def delete_owned_document(
    session_id: str,
    document_id: str,
    user_id: str | None,
    repository: DocumentRepository,
    artifacts: ArtifactStore,
) -> str:
    # UUIDs are case-insensitive in URLs; the repository stores the canonical lowercase form.
    document_id = parse_document_id(document_id)
    # Take a reference on the gate for the whole operation: the deletion barrier must not
    # be evicted and replaced while this worker/reference still touches it.
    gate = acquire_scope_gate(session_id)
    try:
        if gate.is_broken():
            raise _scope_inconsistent()
        intent = gate.register_deletion_intent()
    except BaseException:
        release_scope_gate(session_id)
        raise
    acquired = False
    # The DB outcome must be definite before the barrier can become usable again.
    db_attempted = False
    db_resolved = False
    try:
        # Acquire by polling a non-blocking check. This is cancellation-safe: a request
        # cancelled during the wait removes only its own FIFO ticket and leaves no thread
        # blocked on a barrier it can no longer observe.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + get_settings().delete_barrier_timeout_seconds
        while True:
            if gate.try_acquire_deletion(intent):
                acquired = True
                break
            if gate.is_broken():
                raise _scope_inconsistent()
            if loop.time() >= deadline:
                raise _document_busy()
            await asyncio.sleep(_POLL_SECONDS)

        # Ownership is re-read under the barrier with a bounded row lock. The route's
        # preflight is DB-only and may be stale by the time we get here.
        record = await repository.confirm_row(
            session_id,
            document_id,
            user_id,
            lock_timeout_seconds=get_settings().delete_db_confirm_timeout_seconds,
        )
        if record is None:
            raise _not_found()

        # Non-mutating preflight against the authoritative signed artifacts. It must pass
        # before the local cache is reconciled or anything is deleted. The synchronous
        # artifact store may perform network I/O (R2), so every call runs in a tracked
        # thread. On cancellation the helper waits for the real thread completion before
        # propagating, so the barrier is never released while a thread still mutates state.
        async def _offload(kind: str, fn, *args, **kwargs):
            handle = start_tracked_thread(
                kind,
                fn,
                *args,
                context=WorkerContext(
                    session_id=session_id, document_id=document_id
                ),
                **kwargs,
            )
            try:
                return await handle.wait()
            except asyncio.CancelledError:
                await handle.wait_for_completion(suppress_errors=True)
                raise

        try:
            await _offload(
                "deletion-preflight",
                artifacts.validate_deletion_target,
                session_id,
                user_id,
                document_id,
                record.file_type,
                record.object_key,
            )
        except ArtifactConsistencyError:
            logger.exception("DOCUMENT_DELETE_PRECHECK_FAILED")
            audit_event(
                "artifact_integrity_failure",
                "failure",
                actor_id=user_id,
                session_id=session_id,
                reason="preflight_failed",
                document_id=document_id,
            )
            gate.mark_broken()
            raise _scope_inconsistent() from None

        # Durable snapshot from the authoritative store, taken while the barrier excludes all
        # other activity. In R2 mode this also hydrates the cache; it performs no destructive
        # mutation, so a failure here leaves the store, database and cache untouched.
        snapshot = await _offload(
            "deletion-snapshot",
            artifacts.prepare_deletion,
            session_id,
            user_id,
            document_id,
            record.file_type,
        )

        removed_vector_ids: set[int] = set()
        destructive_started = False

        async def _compensate() -> None:
            # Failure before the authoritative row was touched: put the exact pre-deletion
            # artifact state back and verify it. If that cannot be verified, fail closed.
            try:
                await _offload(
                    "deletion-compensate",
                    artifacts.restore_deletion,
                    session_id,
                    user_id,
                    document_id,
                    record.file_type,
                    snapshot,
                )
            except asyncio.CancelledError:
                # _offload waits for the restore thread before propagating, but a suppressed
                # thread error means the artifact state is unknown. Never release the scope
                # as usable without a verified restore.
                logger.warning("DOCUMENT_DELETE_COMPENSATION_CANCELLED")
                gate.mark_broken()
                raise
            except Exception:
                logger.exception("DOCUMENT_DELETE_COMPENSATION_FAILED")
                gate.mark_broken()
                raise _scope_inconsistent() from None

        try:
            # Capture the vector IDs before deletion so the FAISS ID map can be checked
            # afterwards for stale entries that metadata alone would not reveal. This is a
            # synchronous file/FAISS read, so it runs in a tracked worker (registered before
            # any destructive step, so a shutdown refusal leaves nothing mutated).
            chunks = await _offload(
                "deletion-vector-ids", vector_store.list_chunks, session_id, document_id
            )
            removed_vector_ids = {chunk.vector_id for chunk in chunks}

            def _delete_local_and_verify() -> str:
                # All destructive local/R2 steps run in ONE tracked worker. Later steps must
                # not register new workers: once shutdown starts, draining refuses new work,
                # and an already-running deletion must still be allowed to finish. That is
                # why the pre-DB registry/vector absence check also runs inside this worker
                # (it does synchronous file/FAISS reads); only the post-DB check stays on the
                # loop, because no new worker may be registered after a mutation began.
                nonlocal destructive_started
                destructive_started = True
                canonical = document_service.delete_document(
                    session_id,
                    document_id,
                    user_id=user_id,
                    artifact_store=artifacts,
                )
                artifacts.delete_document(
                    session_id, user_id, document_id, record.file_type
                )
                # Before the authoritative row is touched, prove that local and durable
                # artifacts agree and that the upload is gone from both.
                artifacts.verify_deletion(
                    session_id, user_id, document_id, record.file_type
                )
                # Registry + vector membership must agree with the deletion too. A failure
                # here raises; the caller compensates because the DB has not been touched.
                _verify_deleted(
                    session_id, document_id, removed_vector_ids, gate, after_db=False
                )
                return canonical

            canonical_id = await _offload("deletion-artifacts", _delete_local_and_verify)
        except asyncio.CancelledError:
            # _offload already waits for the real thread completion before re-raising, so
            # compensation can safely observe a stable artifact state. Never release the
            # barrier while a worker is still mutating.
            if destructive_started:
                await _compensate()
            raise
        except BaseException:
            # If the destructive worker was never registered (for example shutdown started
            # first), nothing was mutated, so there is nothing to restore.
            if destructive_started:
                await _compensate()
            raise

        # C1: the DELETE runs in its own task and is shielded from request cancellation.
        # Once the DB has been touched, artifacts are NEVER restored: the DELETE may have
        # committed, and restoring would resurrect deleted text.
        db_attempted = True
        db_task = asyncio.ensure_future(repository.delete(session_id, document_id, user_id))
        try:
            deleted = await asyncio.shield(db_task)
        except asyncio.CancelledError:
            # The shielded task keeps running. Its outcome is unknown here, so the finally
            # block marks the scope BROKEN before releasing the barrier.
            db_task.add_done_callback(_log_db_task_outcome)
            raise
        except Exception:
            logger.exception("DOCUMENT_DELETE_AMBIGUOUS")
            absent = await _confirm_absent(repository, session_id, document_id, user_id)
            db_resolved = True
            if not absent:
                gate.mark_broken()
                raise _scope_inconsistent() from None
            # The row is gone: the DELETE committed even though its response was lost.
            _verify_deleted(
                session_id, document_id, removed_vector_ids, gate, after_db=True
            )
            return canonical_id

        if deleted is None:
            # The DELETE matched no row. Confirm the row is really absent before treating
            # this as a committed deletion; a still-present row means artifacts and DB
            # disagree, which fails closed.
            absent = await _confirm_absent(repository, session_id, document_id, user_id)
            db_resolved = True
            if not absent:
                gate.mark_broken()
                raise _scope_inconsistent() from None
            # Artifacts were cleaned above and must not be restored.
            _verify_deleted(
                session_id, document_id, removed_vector_ids, gate, after_db=True
            )
            raise _not_found()
        db_resolved = True
        _verify_deleted(session_id, document_id, removed_vector_ids, gate, after_db=True)
        return canonical_id
    finally:
        if db_attempted and not db_resolved:
            # Cancellation, confirmation timeout, or a DB failure we could not resolve:
            # the scope must not become usable again.
            gate.mark_broken()
        try:
            if acquired:
                gate.release_deletion()
            else:
                gate.abandon_deletion(intent)
        finally:
            # Only now, after the barrier is released/abandoned and every worker that could
            # touch this scope has completed, is the gate reference safe to drop.
            release_scope_gate(session_id)


async def purge_owned_document(
    session_id: str,
    document_id: str,
    user_id: str | None,
    repository: DocumentRepository,
    artifacts: ArtifactStore,
) -> str:
    """Owner-authorized recovery for an unrecoverable document (corrupt/missing artifacts).

    Deletes the authoritative DB row so broken historical sessions no longer block `/chat`,
    and best-effort cleans up any remaining local/durable artifacts for that document without
    weakening fail-closed retrieval or affecting other healthy sessions.
    """
    document_id = parse_document_id(document_id)
    record = await repository.confirm_row(
        session_id,
        document_id,
        user_id,
        lock_timeout_seconds=get_settings().delete_db_confirm_timeout_seconds,
    )
    if record is None:
        raise _not_found()

    deleted = await repository.delete(session_id, document_id, user_id)
    if deleted is None:
        raise _not_found()

    remaining_in_scope = [
        item
        for item in (
            await repository.list(session_id, user_id)
            if user_id is None
            else await repository.list_for_user(user_id)
        )
        if item.session_id == session_id
    ]

    def _cleanup_artifacts() -> None:
        with session_lock(session_id):
            upload_path(session_id, document_id, record.file_type).unlink(missing_ok=True)
            try:
                artifacts.delete_document(session_id, user_id, document_id, record.file_type)
            except Exception:
                logger.warning("PURGE_DURABLE_UPLOAD_CLEANUP_FAILED (continuing)")
                audit_event(
                    "orphan_cleanup_failure",
                    "failure",
                    actor_id=user_id,
                    session_id=session_id,
                    reason="purge_durable_upload",
                    document_id=document_id,
                )
            if not remaining_in_scope:
                for path in (
                    registry_path(session_id),
                    registry_path(session_id).with_name("documents.json.sig"),
                    chunks_path(session_id),
                    chunks_path(session_id).with_name("chunks.json.sig"),
                    index_path(session_id),
                    index_path(session_id).with_name("index.faiss.sig"),
                ):
                    path.unlink(missing_ok=True)
                return
            try:
                document_service.delete_document(
                    session_id, document_id, user_id=user_id, artifact_store=artifacts
                )
            except Exception:
                logger.warning("PURGE_SESSION_ARTIFACT_REPAIR_SKIPPED (continuing)")
                audit_event(
                    "orphan_cleanup_failure",
                    "failure",
                    actor_id=user_id,
                    session_id=session_id,
                    reason="purge_session_repair",
                    document_id=document_id,
                )

    handle = start_tracked_thread(
        "document-purge",
        _cleanup_artifacts,
        context=WorkerContext(session_id=session_id, document_id=document_id),
    )
    try:
        await handle.wait()
    except asyncio.CancelledError:
        await handle.wait_for_completion(suppress_errors=True)
        raise
    return document_id
