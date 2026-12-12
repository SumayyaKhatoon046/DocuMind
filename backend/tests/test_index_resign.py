"""Tests for the local-only INDEX_SIGNING_KEY rotation tool.

No test reads backend/.env, contacts a network service, touches PostgreSQL/R2, or writes
inside a real storage tree. Everything runs under pytest's tmp_path.
"""

import hashlib
import hmac
import json
import os
import shutil
import subprocess
import uuid

import faiss
import numpy as np
import pytest

from app.config import get_settings
from app.maintenance import index_resign as ir
from app.rag.vector_store import STORE_VERSION, ChunkFile, StoredChunk
from app.schemas import DocumentOut, DocumentStatus

DIM = 8
OLD = "old-" + "k" * 44
NEW = "new-" + "k" * 44
WRONG = "wrong-" + "k" * 42


@pytest.fixture(autouse=True)
def _clear_settings_cache():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


# --------------------------------------------------------------------------- fixtures


def _hmac_hex(key: str, data: bytes) -> str:
    return hmac.new(key.encode("utf-8"), data, hashlib.sha256).hexdigest()


def _write_signed(path, data: bytes, key: str = OLD) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    path.with_name(path.name + ".sig").write_text(_hmac_hex(key, data), encoding="utf-8")


def _sign_existing(path, key: str = OLD) -> None:
    path.with_name(path.name + ".sig").write_text(
        _hmac_hex(key, path.read_bytes()), encoding="utf-8"
    )


def _make_doc(
    document_id=None,
    *,
    filename="report.pdf",
    file_type="pdf",
    size_bytes=1234,
    chunk_count=2,
    status=DocumentStatus.READY,
):
    return DocumentOut(
        document_id=document_id or str(uuid.uuid4()),
        filename=filename,
        file_type=file_type,
        size_bytes=size_bytes,
        status=status,
        chunk_count=chunk_count,
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )


def _make_meta(session_id: str, documents) -> ChunkFile:
    chunks = []
    vector_id = 0
    for document in documents:
        for index in range(document.chunk_count):
            chunks.append(
                StoredChunk(
                    document_id=document.document_id,
                    filename=document.filename,
                    page_number=1,
                    chunk_index=index,
                    char_count=len("SENTINEL_CHUNK_TEXT"),
                    text="SENTINEL_CHUNK_TEXT",
                    vector_id=vector_id,
                )
            )
            vector_id += 1
    return ChunkFile(
        version=STORE_VERSION,
        session_id=session_id,
        dimension=DIM,
        embedding_model="test-embedding",
        next_id=vector_id,
        chunks=chunks,
    )


def _write_index(path, meta: ChunkFile) -> None:
    index = faiss.IndexIDMap2(faiss.IndexFlatIP(meta.dimension))
    if meta.chunks:
        vectors = np.zeros((len(meta.chunks), meta.dimension), dtype=np.float32)
        for position in range(len(meta.chunks)):
            vectors[position, position % meta.dimension] = 1.0
        ids = np.array([chunk.vector_id for chunk in meta.chunks], dtype=np.int64)
        index.add_with_ids(vectors, ids)
    faiss.write_index(index, str(path))


def make_session(
    storage,
    *,
    key=OLD,
    session_id=None,
    documents=None,
    with_chunks=True,
    with_index=True,
    with_upload=True,
    registry_session=None,
    chunk_file_session=None,
    dimension=DIM,
):
    session_id = session_id or str(uuid.uuid4())
    session_dir = storage / "sessions" / session_id
    session_dir.mkdir(parents=True, exist_ok=True)
    documents = documents or [_make_doc()]
    registry = {
        "version": 1,
        "session_id": registry_session or session_id,
        "documents": [document.model_dump(mode="json") for document in documents],
    }
    _write_signed(
        session_dir / "documents.json",
        json.dumps(registry).encode("utf-8"),
        key,
    )

    meta = _make_meta(session_id, documents)
    meta = meta.model_copy(update={"dimension": dimension})
    if chunk_file_session is not None:
        meta = meta.model_copy(update={"session_id": chunk_file_session})

    if with_chunks:
        _write_signed(
            session_dir / "chunks.json",
            json.dumps(meta.model_dump(mode="json")).encode("utf-8"),
            key,
        )
    if with_index:
        index_path = session_dir / "index.faiss"
        _write_index(index_path, meta)
        _sign_existing(index_path, key)

    if with_upload:
        uploads = session_dir / "uploads"
        uploads.mkdir(exist_ok=True)
        for document in documents:
            (uploads / f"{document.document_id}.{document.file_type}").write_bytes(
                b"x" * document.size_bytes
            )
    return session_id, documents


def snapshot_tree(root):
    state = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_file():
            stat = path.stat()
            state[relative] = (
                "file",
                stat.st_size,
                stat.st_mtime_ns,
                hashlib.sha256(path.read_bytes()).hexdigest(),
            )
        elif path.is_dir():
            state[relative] = ("dir",)
    return state


def signature_snapshot(session_dir):
    return {
        path.name: path.read_bytes()
        for path in sorted(session_dir.glob("*.sig"))
    }


def applied_fixture(tmp_path):
    storage = tmp_path / "storage"
    session_id, documents = make_session(storage)
    session_dir = storage / "sessions" / session_id
    originals = signature_snapshot(session_dir)
    backup = tmp_path / "backup"
    result = ir.apply_rotation(storage, OLD, NEW, backup)
    assert result.changed == 3
    return storage, session_id, session_dir, backup, originals


def load_manifest(backup):
    return json.loads((backup / ir.BACKUP_MANIFEST).read_text(encoding="utf-8"))


def save_manifest(backup, payload):
    (backup / ir.BACKUP_MANIFEST).write_text(
        json.dumps(payload, indent=2), encoding="utf-8"
    )


def try_symlink(target, link, *, target_is_directory=False):
    try:
        os.symlink(target, link, target_is_directory=target_is_directory)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not supported in this environment")


# --------------------------------------------------------------------------- inventory


def test_clean_inventory(tmp_path):
    storage = tmp_path / "storage"
    make_session(storage)
    inventory = ir.dry_run(storage, OLD)
    assert inventory.session_count == 1
    assert len(inventory.entries) == 3
    assert all(entry.status == "valid_old" for entry in inventory.entries)
    assert not inventory.has_blocking


def test_dry_run_performs_zero_writes(tmp_path):
    storage = tmp_path / "storage"
    make_session(storage)
    make_session(storage, with_chunks=False, with_index=False)
    before = snapshot_tree(storage)
    ir.dry_run(storage, OLD)
    after = snapshot_tree(storage)
    assert after == before
    assert not any(path.endswith(".tmp") for path in after)


def test_orphaned_and_prior_sessions_are_enumerated(tmp_path):
    storage = tmp_path / "storage"
    first, _ = make_session(storage)
    second, _ = make_session(storage, with_chunks=False, with_index=False)
    third, _ = make_session(storage)
    inventory = ir.dry_run(storage, OLD)
    assert inventory.session_count == 3
    assert {first, second, third} <= {entry.session_id for entry in inventory.entries}


def test_registry_only_session_is_normal(tmp_path):
    storage = tmp_path / "storage"
    make_session(storage, with_chunks=False, with_index=False)
    inventory = ir.dry_run(storage, OLD)
    assert inventory.has_blocking is False
    assert [entry.label for entry in inventory.entries] == ["documents.json"]


def test_missing_signature_is_blocking(tmp_path):
    storage = tmp_path / "storage"
    session_id, _ = make_session(storage)
    (storage / "sessions" / session_id / "documents.json.sig").unlink()
    inventory = ir.dry_run(storage, OLD)
    entry = next(item for item in inventory.entries if item.label == "documents.json")
    assert entry.status == "missing_sig"
    assert entry.blocking
    assert inventory.has_blocking


def test_orphan_signature_is_blocking(tmp_path):
    storage = tmp_path / "storage"
    session_id, _ = make_session(storage, with_chunks=False, with_index=False)
    (storage / "sessions" / session_id / "chunks.json.sig").write_text(
        "0" * 64, encoding="utf-8"
    )
    inventory = ir.dry_run(storage, OLD)
    entry = next(item for item in inventory.entries if item.label == "chunks.json")
    assert entry.status == "orphan_sig"
    assert entry.blocking


def test_invalid_signature_is_blocking(tmp_path):
    storage = tmp_path / "storage"
    session_id, _ = make_session(storage)
    (storage / "sessions" / session_id / "index.faiss.sig").write_text(
        "0" * 64, encoding="utf-8"
    )
    inventory = ir.dry_run(storage, OLD)
    entry = next(item for item in inventory.entries if item.label == "index.faiss")
    assert entry.status == "invalid_sig"
    assert entry.blocking


def test_malformed_registry_is_blocking(tmp_path):
    storage = tmp_path / "storage"
    session_id, _ = make_session(storage)
    path = storage / "sessions" / session_id / "documents.json"
    _write_signed(path, b"{", OLD)
    inventory = ir.dry_run(storage, OLD)
    entry = next(item for item in inventory.entries if item.label == "documents.json")
    assert entry.status == "parse_error"
    assert entry.blocking


def test_malformed_chunks_is_blocking(tmp_path):
    storage = tmp_path / "storage"
    session_id, _ = make_session(storage)
    path = storage / "sessions" / session_id / "chunks.json"
    _write_signed(path, b"{", OLD)
    inventory = ir.dry_run(storage, OLD)
    entry = next(item for item in inventory.entries if item.label == "chunks.json")
    assert entry.status == "parse_error"
    assert entry.blocking


def test_corrupt_index_is_blocking(tmp_path):
    storage = tmp_path / "storage"
    session_id, _ = make_session(storage)
    path = storage / "sessions" / session_id / "index.faiss"
    _write_signed(path, b"not-a-faiss-index", OLD)
    inventory = ir.dry_run(storage, OLD)
    entry = next(item for item in inventory.entries if item.label == "index.faiss")
    assert entry.status == "parse_error"
    assert entry.blocking


def test_incomplete_pair_is_blocking(tmp_path):
    storage = tmp_path / "storage"
    make_session(storage, with_index=False)
    inventory = ir.dry_run(storage, OLD)
    assert inventory.has_blocking
    assert any(issue.code == "incomplete_pair" for issue in inventory.blocking_issues)


def test_session_mismatch_is_blocking(tmp_path):
    storage = tmp_path / "storage"
    make_session(storage, registry_session=str(uuid.uuid4()))
    inventory = ir.dry_run(storage, OLD)
    assert inventory.has_blocking
    assert any(issue.code == "session_mismatch" for issue in inventory.blocking_issues)


def test_upload_missing_is_warning_only(tmp_path):
    storage = tmp_path / "storage"
    session_id, documents = make_session(storage)
    (storage / "sessions" / session_id / "uploads" / f"{documents[0].document_id}.pdf").unlink()
    inventory = ir.dry_run(storage, OLD)
    assert not inventory.has_blocking
    assert any(issue.code == "upload_missing" for issue in inventory.warnings)


def test_upload_size_mismatch_is_warning_only(tmp_path):
    storage = tmp_path / "storage"
    session_id, documents = make_session(storage)
    (storage / "sessions" / session_id / "uploads" / f"{documents[0].document_id}.pdf").write_bytes(
        b"short"
    )
    inventory = ir.dry_run(storage, OLD)
    assert not inventory.has_blocking
    assert any(issue.code == "upload_size_mismatch" for issue in inventory.warnings)


def test_noncanonical_session_directory_blocks_apply_and_is_never_removed(tmp_path):
    storage = tmp_path / "storage"
    make_session(storage)
    decoy = storage / "sessions" / "not-a-uuid"
    _write_signed(decoy / "documents.json", b"{}", OLD)
    inventory = ir.dry_run(storage, OLD)
    assert inventory.session_count == 1
    assert inventory.has_blocking
    assert any(
        issue.code == "noncanonical_session" for issue in inventory.blocking_issues
    )
    assert all(entry.session_id != "not-a-uuid" for entry in inventory.entries)

    backup = tmp_path / "backup"
    before = snapshot_tree(storage)
    with pytest.raises(ir.ResignError):
        ir.apply_rotation(storage, OLD, NEW, backup)
    assert decoy.exists()
    assert snapshot_tree(storage) == before
    assert not backup.exists()


def test_empty_session_is_warned(tmp_path):
    storage = tmp_path / "storage"
    (storage / "sessions" / str(uuid.uuid4())).mkdir(parents=True)
    inventory = ir.dry_run(storage, OLD)
    assert not inventory.has_blocking
    assert any(issue.code == "empty_session" for issue in inventory.warnings)


def test_backup_files_outside_sessions_are_not_enumerated(tmp_path):
    storage = tmp_path / "storage"
    make_session(storage)
    decoy = storage / "backups" / "sessions" / str(uuid.uuid4())
    _write_signed(decoy / "documents.json", b"{}", OLD)
    inventory = ir.dry_run(storage, OLD)
    assert inventory.session_count == 1
    assert len(inventory.entries) == 3


# --------------------------------------------------------------------------- path safety


def test_symlinked_session_directory_is_blocked(tmp_path):
    storage = tmp_path / "storage"
    (storage / "sessions").mkdir(parents=True)
    real_storage = tmp_path / "real-storage"
    session_id, _ = make_session(real_storage)
    link = storage / "sessions" / session_id
    try_symlink(real_storage / "sessions" / session_id, link, target_is_directory=True)
    inventory = ir.dry_run(storage, OLD)
    assert inventory.has_blocking
    assert any(issue.code == "path_escape" for issue in inventory.blocking_issues)


def test_symlinked_artifact_is_blocked(tmp_path):
    storage = tmp_path / "storage"
    session_id, _ = make_session(storage)
    session_dir = storage / "sessions" / session_id
    outside = tmp_path / "outside-documents.json"
    (session_dir / "documents.json").replace(outside)
    try_symlink(outside, session_dir / "documents.json")
    inventory = ir.dry_run(storage, OLD)
    assert inventory.has_blocking
    assert any(issue.code == "path_escape" for issue in inventory.blocking_issues)


@pytest.mark.skipif(os.name != "nt", reason="Windows junction test")
def test_windows_junction_session_is_blocked(tmp_path):
    storage = tmp_path / "storage"
    (storage / "sessions").mkdir(parents=True)
    target = tmp_path / "junction-target"
    target.mkdir()
    (target / "marker.txt").write_text("x", encoding="utf-8")
    link = storage / "sessions" / str(uuid.uuid4())
    completed = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        pytest.skip("junction creation is not available in this environment")
    try:
        inventory = ir.dry_run(storage, OLD)
        assert inventory.has_blocking
        assert any(issue.code == "path_escape" for issue in inventory.blocking_issues)
    finally:
        os.rmdir(link)


# --------------------------------------------------------------------------- apply


def test_apply_changes_only_signatures_and_preserves_data(tmp_path):
    storage = tmp_path / "storage"
    session_id, _ = make_session(storage)
    session_dir = storage / "sessions" / session_id
    data_before = {
        name: hashlib.sha256((session_dir / name).read_bytes()).hexdigest()
        for name in ir.ARTIFACT_NAMES
    }
    signatures_before = signature_snapshot(session_dir)
    backup = tmp_path / "backup"

    result = ir.apply_rotation(storage, OLD, NEW, backup)

    assert result.changed == 3
    assert result.backup_dir == backup
    assert result.journal_path == backup / ir.APPLY_JOURNAL
    for name in ir.ARTIFACT_NAMES:
        assert hashlib.sha256((session_dir / name).read_bytes()).hexdigest() == data_before[name]
        assert (session_dir / f"{name}.sig").read_bytes() != signatures_before[f"{name}.sig"]
        assert (
            (session_dir / f"{name}.sig").read_text(encoding="utf-8").strip()
            == ir.hmac_file(session_dir / name, NEW.encode("utf-8"))
        )
    assert (backup / ir.BACKUP_MANIFEST).exists()
    journal = json.loads((backup / ir.APPLY_JOURNAL).read_text(encoding="utf-8"))
    assert journal["complete"] is True
    assert journal["status"] == "completed"
    assert "Signatures changed: 3" in result.report
    assert "does not independently establish authenticity" in result.report


def test_apply_refuses_blocking_and_writes_nothing(tmp_path):
    storage = tmp_path / "storage"
    session_id, _ = make_session(storage)
    session_dir = storage / "sessions" / session_id
    (session_dir / "index.faiss.sig").write_text("0" * 64, encoding="utf-8")
    backup = tmp_path / "backup"
    before = snapshot_tree(storage)

    with pytest.raises(ir.ResignError):
        ir.apply_rotation(storage, OLD, NEW, backup)

    assert not backup.exists()
    assert snapshot_tree(storage) == before


def test_apply_refuses_missing_signature_and_never_signs(tmp_path):
    storage = tmp_path / "storage"
    session_id, _ = make_session(storage)
    session_dir = storage / "sessions" / session_id
    (session_dir / "chunks.json.sig").unlink()
    backup = tmp_path / "backup"
    before = signature_snapshot(session_dir)

    with pytest.raises(ir.ResignError):
        ir.apply_rotation(storage, OLD, NEW, backup)

    assert signature_snapshot(session_dir) == before
    assert not backup.exists()


def test_apply_is_idempotent(tmp_path):
    storage = tmp_path / "storage"
    session_id, _ = make_session(storage)
    session_dir = storage / "sessions" / session_id
    first_backup = tmp_path / "backup-1"
    ir.apply_rotation(storage, OLD, NEW, first_backup)
    after_first = signature_snapshot(session_dir)

    second_backup = tmp_path / "backup-2"
    result = ir.apply_rotation(storage, OLD, NEW, second_backup)

    assert result.changed == 0
    assert result.skipped == 3
    assert not second_backup.exists()
    assert signature_snapshot(session_dir) == after_first


def test_zero_change_apply_creates_no_backup(tmp_path):
    storage = tmp_path / "storage"
    make_session(storage, key=NEW)
    backup = tmp_path / "should-not-exist"
    result = ir.apply_rotation(storage, OLD, NEW, backup)
    assert result.changed == 0
    assert not backup.exists()
    assert "No backup directory was created" in result.report


def test_apply_refuses_same_old_and_new_key(tmp_path):
    storage = tmp_path / "storage"
    make_session(storage)
    with pytest.raises(ir.KeyConfigurationError):
        ir.apply_rotation(storage, OLD, OLD, tmp_path / "backup")


# --------------------------------------------------------------------------- backup isolation


def test_backup_inside_storage_root_is_refused(tmp_path):
    storage = tmp_path / "storage"
    make_session(storage)
    backup = storage / "backups"
    with pytest.raises(ir.ConfigError):
        ir.apply_rotation(storage, OLD, NEW, backup)
    assert not backup.exists()


def test_backup_equal_to_storage_root_is_refused(tmp_path):
    storage = tmp_path / "storage"
    make_session(storage)
    with pytest.raises(ir.ConfigError):
        ir.apply_rotation(storage, OLD, NEW, storage)


def test_backup_equal_to_sessions_directory_is_refused(tmp_path):
    storage = tmp_path / "storage"
    make_session(storage)
    with pytest.raises(ir.ConfigError):
        ir.apply_rotation(storage, OLD, NEW, storage / "sessions")


def test_backup_ancestor_of_storage_root_is_refused(tmp_path):
    storage = tmp_path / "storage"
    make_session(storage)
    with pytest.raises(ir.ConfigError):
        ir.apply_rotation(storage, OLD, NEW, tmp_path)


def test_backup_ancestor_of_repository_storage_is_refused(tmp_path):
    repository = tmp_path / "repo"
    storage = repository / "backend" / "storage"
    make_session(storage)
    with pytest.raises(ir.ConfigError):
        ir.apply_rotation(storage, OLD, NEW, repository)


def test_backup_inside_repository_but_outside_storage_is_allowed(tmp_path):
    repository = tmp_path / "repo"
    storage = repository / "backend" / "storage"
    make_session(storage)
    backup = repository / "backups"
    result = ir.apply_rotation(storage, OLD, NEW, backup)
    assert result.changed == 3
    assert backup.exists()


def test_nonempty_backup_directory_is_refused(tmp_path):
    storage = tmp_path / "storage"
    make_session(storage)
    backup = tmp_path / "backup"
    backup.mkdir()
    (backup / "existing.txt").write_text("x", encoding="utf-8")
    with pytest.raises(ir.ConfigError):
        ir.apply_rotation(storage, OLD, NEW, backup)


# --------------------------------------------------------------------------- rollback


def test_rollback_restores_original_signatures(tmp_path):
    storage, session_id, session_dir, backup, originals = applied_fixture(tmp_path)
    result = ir.rollback(storage, OLD, backup)
    assert result.restored == 3
    assert signature_snapshot(session_dir) == originals
    inventory = ir.dry_run(storage, OLD)
    assert not inventory.has_blocking


def test_rollback_refuses_wrong_key_with_zero_writes(tmp_path):
    storage, session_id, session_dir, backup, originals = applied_fixture(tmp_path)
    current = signature_snapshot(session_dir)
    with pytest.raises(ir.ConfigError):
        ir.rollback(storage, WRONG, backup)
    assert signature_snapshot(session_dir) == current


def test_rollback_requires_the_old_key_not_the_configured_new_key(tmp_path):
    storage, session_id, session_dir, backup, originals = applied_fixture(tmp_path)
    current = signature_snapshot(session_dir)
    with pytest.raises(ir.ConfigError):
        ir.rollback(storage, NEW, backup)
    assert signature_snapshot(session_dir) == current


def test_rollback_preflight_failure_causes_zero_writes(tmp_path):
    storage, session_id, session_dir, backup, originals = applied_fixture(tmp_path)
    case = tmp_path / "tampered-backup"
    shutil.copytree(backup, case)
    tampered = case / "sigs" / "sessions" / session_id / "index.faiss.sig"
    tampered.write_text("0" * 64, encoding="utf-8")
    current = signature_snapshot(session_dir)
    with pytest.raises(ir.ConfigError):
        ir.rollback(storage, OLD, case)
    assert signature_snapshot(session_dir) == current


def test_malformed_backup_manifest_is_refused(tmp_path):
    storage, session_id, session_dir, backup, originals = applied_fixture(tmp_path)
    case = tmp_path / "malformed"
    shutil.copytree(backup, case)
    (case / ir.BACKUP_MANIFEST).write_text("{", encoding="utf-8")
    current = signature_snapshot(session_dir)
    with pytest.raises(ir.ConfigError):
        ir.rollback(storage, OLD, case)
    assert signature_snapshot(session_dir) == current


def test_duplicate_backup_manifest_entries_are_refused(tmp_path):
    storage, session_id, session_dir, backup, originals = applied_fixture(tmp_path)
    case = tmp_path / "duplicate"
    shutil.copytree(backup, case)
    payload = load_manifest(case)
    payload["entries"].append(dict(payload["entries"][0]))
    save_manifest(case, payload)
    current = signature_snapshot(session_dir)
    with pytest.raises(ir.ConfigError):
        ir.rollback(storage, OLD, case)
    assert signature_snapshot(session_dir) == current


def test_extra_backup_signature_file_is_refused(tmp_path):
    storage, session_id, session_dir, backup, originals = applied_fixture(tmp_path)
    case = tmp_path / "extra"
    shutil.copytree(backup, case)
    extra = case / "sigs" / "sessions" / session_id / "extra.sig"
    extra.write_text("0" * 64, encoding="utf-8")
    current = signature_snapshot(session_dir)
    with pytest.raises(ir.ConfigError):
        ir.rollback(storage, OLD, case)
    assert signature_snapshot(session_dir) == current


def test_out_of_scope_manifest_entry_is_refused(tmp_path):
    storage, session_id, session_dir, backup, originals = applied_fixture(tmp_path)
    case = tmp_path / "out-of-scope"
    shutil.copytree(backup, case)
    payload = load_manifest(case)
    payload["entries"][0]["relative_path"] = "sessions/../escape.sig"
    save_manifest(case, payload)
    current = signature_snapshot(session_dir)
    with pytest.raises(ir.ConfigError):
        ir.rollback(storage, OLD, case)
    assert signature_snapshot(session_dir) == current


def test_incomplete_apply_journal_is_detected(tmp_path):
    storage, session_id, session_dir, backup, originals = applied_fixture(tmp_path)
    journal_path = backup / ir.APPLY_JOURNAL
    journal = json.loads(journal_path.read_text(encoding="utf-8"))
    journal["complete"] = False
    journal["status"] = "in_progress"
    journal_path.write_text(json.dumps(journal), encoding="utf-8")

    with pytest.raises(ir.ConfigError):
        ir.apply_rotation(storage, OLD, NEW, backup)

    current = signature_snapshot(session_dir)
    with pytest.raises(ir.ConfigError):
        ir.rollback(storage, OLD, backup)
    assert signature_snapshot(session_dir) == current

    result = ir.rollback(storage, OLD, backup, acknowledge_incomplete=True)
    assert result.restored == 3
    assert signature_snapshot(session_dir) == originals


def test_malformed_apply_journal_is_refused(tmp_path):
    storage, session_id, session_dir, backup, originals = applied_fixture(tmp_path)
    (backup / ir.APPLY_JOURNAL).write_text("{", encoding="utf-8")
    current = signature_snapshot(session_dir)
    with pytest.raises(ir.ConfigError):
        ir.rollback(storage, OLD, backup)
    assert signature_snapshot(session_dir) == current
    with pytest.raises(ir.ConfigError):
        ir.apply_rotation(storage, OLD, NEW, backup)


# --------------------------------------------------------------------------- keys / reporting


@pytest.mark.parametrize("value", ["", "short", "REPLACE_ME" + "k" * 40])
def test_invalid_key_values_are_rejected(value):
    with pytest.raises(ir.KeyConfigurationError):
        ir.validate_key_text(value, "old")


def test_streaming_hmac_and_sha256_match_hashlib(tmp_path):
    data = os.urandom(2 * 1024 * 1024 + 17)
    path = tmp_path / "large.bin"
    path.write_bytes(data)
    key = b"k" * 32
    assert ir.sha256_file(path) == hashlib.sha256(data).hexdigest()
    assert (
        ir.hmac_file(path, key)
        == hmac.new(key, data, hashlib.sha256).hexdigest()
    )


def test_manifest_excludes_keys_and_document_text(tmp_path, monkeypatch, capsys):
    storage = tmp_path / "storage"
    document = _make_doc(filename="TOPSECRETNAME.pdf")
    make_session(storage, documents=[document])
    monkeypatch.setenv("STORAGE_DIR", str(storage))
    monkeypatch.setenv("STORAGE_BACKEND", "local")
    monkeypatch.setenv("INDEX_SIGNING_KEY", OLD)
    get_settings.cache_clear()
    manifest = tmp_path / "manifest.json"

    rc = ir.main(["--manifest", str(manifest)])
    assert rc == 0
    text = manifest.read_text(encoding="utf-8")
    assert OLD not in text
    assert NEW not in text
    assert "TOPSECRETNAME" not in text
    assert "SENTINEL_CHUNK_TEXT" not in text
    assert "does not independently establish authenticity" in text
    capsys.readouterr()


def test_help_and_reports_include_limitation(tmp_path, monkeypatch, capsys):
    with pytest.raises(SystemExit) as raised:
        ir.main(["--help"])
    assert raised.value.code == 0
    help_text = capsys.readouterr().out
    assert "does not independently establish authenticity" in help_text
    assert "protected location" in help_text

    storage = tmp_path / "storage"
    make_session(storage)
    monkeypatch.setenv("STORAGE_DIR", str(storage))
    monkeypatch.setenv("STORAGE_BACKEND", "local")
    monkeypatch.setenv("INDEX_SIGNING_KEY", OLD)
    get_settings.cache_clear()
    assert ir.main([]) == 0
    report_text = capsys.readouterr().out
    assert "does not independently establish authenticity" in report_text
    assert "Dry run: no files were modified." in report_text
    assert "Backup guidance" in report_text


# --------------------------------------------------------------------------- CLI


def _set_cli_env(monkeypatch, storage, key=OLD, backend="local"):
    monkeypatch.setenv("STORAGE_DIR", str(storage))
    monkeypatch.setenv("STORAGE_BACKEND", backend)
    monkeypatch.setenv("INDEX_SIGNING_KEY", key)
    get_settings.cache_clear()


def test_cli_dry_run_exit_zero(tmp_path, monkeypatch, capsys):
    storage = tmp_path / "storage"
    make_session(storage)
    _set_cli_env(monkeypatch, storage)
    assert ir.main([]) == 0
    assert "Mode: dry-run" in capsys.readouterr().out


def test_cli_refuses_non_local_storage_backend(tmp_path, monkeypatch, capsys):
    storage = tmp_path / "storage"
    make_session(storage)
    _set_cli_env(monkeypatch, storage, backend="r2")
    assert ir.main([]) == 2
    assert "local-only" in capsys.readouterr().err


def test_cli_apply_requires_new_key_without_tty(tmp_path, monkeypatch, capsys):
    storage = tmp_path / "storage"
    make_session(storage)
    _set_cli_env(monkeypatch, storage)
    backup = tmp_path / "backup"
    assert ir.main(["--apply", "--backup-dir", str(backup)]) == 3
    assert not backup.exists()
    captured = capsys.readouterr()
    assert NEW not in captured.out
    assert NEW not in captured.err


def test_cli_rollback_requires_explicit_old_key(tmp_path, monkeypatch, capsys):
    storage = tmp_path / "storage"
    session_id, _ = make_session(storage)
    session_dir = storage / "sessions" / session_id
    backup = tmp_path / "backup"
    ir.apply_rotation(storage, OLD, NEW, backup)
    _set_cli_env(monkeypatch, storage, key=NEW)
    before = signature_snapshot(session_dir)

    assert ir.main(["--rollback", "--backup-dir", str(backup)]) == 3
    assert signature_snapshot(session_dir) == before
    captured = capsys.readouterr()
    assert OLD not in captured.out
    assert OLD not in captured.err


def test_cli_apply_with_new_key_env_and_rollback_with_old_key_env(tmp_path, monkeypatch, capsys):
    storage = tmp_path / "storage"
    session_id, _ = make_session(storage)
    session_dir = storage / "sessions" / session_id
    originals = signature_snapshot(session_dir)
    backup = tmp_path / "backup"
    _set_cli_env(monkeypatch, storage)
    monkeypatch.setenv("DOCUMIND_NEW_KEY", NEW)
    monkeypatch.setenv("DOCUMIND_OLD_KEY", OLD)

    assert (
        ir.main(
            [
                "--apply",
                "--backup-dir",
                str(backup),
                "--new-key-env",
                "DOCUMIND_NEW_KEY",
            ]
        )
        == 0
    )
    assert signature_snapshot(session_dir) != originals

    assert ir.main(["--rollback", "--backup-dir", str(backup), "--old-key-env", "DOCUMIND_OLD_KEY"]) == 0
    assert signature_snapshot(session_dir) == originals
    captured = capsys.readouterr()
    assert OLD not in captured.out
    assert NEW not in captured.out
    assert OLD not in captured.err
    assert NEW not in captured.err


# --------------------------------------------------------------------------- remediation
# Regression tests for the security-review findings F1-F14.


def test_open_regular_refuses_final_symlink(tmp_path):
    """F1: the read handle itself refuses a swapped final-component reparse point."""
    target = tmp_path / "real.bin"
    target.write_bytes(b"data")
    link = tmp_path / "link.bin"
    try_symlink(target, link)
    with pytest.raises(ir.PathSafetyError):
        ir._open_regular(link)
    with pytest.raises(ir.PathSafetyError):
        ir._read_bytes(link)


@pytest.mark.skipif(os.name != "nt", reason="Windows junction test")
def test_windows_backup_junction_is_refused(tmp_path):
    """F6: a backup path swapped for a junction is refused before any write."""
    storage = tmp_path / "storage"
    make_session(storage)
    target = tmp_path / "junction-target"
    target.mkdir()
    link = tmp_path / "backup-junction"
    completed = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        pytest.skip("junction creation is not available in this environment")
    try:
        with pytest.raises(ir.PathSafetyError):
            ir.apply_rotation(storage, OLD, NEW, link)
        assert not any(target.iterdir())
    finally:
        os.rmdir(link)


def test_backup_copy_is_flushed_then_verified(tmp_path, monkeypatch):
    """F2: backup copies are fsynced and an existing destination is never reused."""
    source = tmp_path / "original.sig"
    source.write_text("a" * 64, encoding="utf-8")
    destination = tmp_path / "copied.sig"
    calls = []
    real_fsync = ir.os.fsync

    def counting_fsync(fd):
        calls.append(fd)
        return real_fsync(fd)

    monkeypatch.setattr(ir.os, "fsync", counting_fsync)
    ir._durable_copy(source, destination)
    assert destination.read_text(encoding="utf-8") == source.read_text(encoding="utf-8")
    assert calls
    with pytest.raises(ir.ConfigError):
        ir._durable_copy(source, destination)


def test_maintenance_lock_is_exclusive_and_never_unlinked(tmp_path):
    """F3: the lock is exclusive and is not auto-broken or removed."""
    storage = tmp_path / "storage"
    make_session(storage)
    path = ir.lock_path(storage)
    with ir.maintenance_lock(storage):
        with pytest.raises(ir.LockError):
            with ir.maintenance_lock(storage):
                pass
    assert path.exists()
    with ir.maintenance_lock(storage):
        pass
    assert path.exists()


def test_stale_lock_file_is_reacquired_without_breaking(tmp_path):
    """F3: a leftover file with no OS lock is re-acquired, not deleted or trusted."""
    storage = tmp_path / "storage"
    make_session(storage)
    path = ir.lock_path(storage)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"pid": 999999}', encoding="utf-8")
    with ir.maintenance_lock(storage):
        pass
    assert path.exists()


def test_repeat_apply_with_completed_backup_is_recognized(tmp_path):
    """F4: a genuine repeat apply is recognised and the original backup is untouched."""
    storage = tmp_path / "storage"
    make_session(storage)
    backup = tmp_path / "backup"
    first = ir.apply_rotation(storage, OLD, NEW, backup)
    assert first.changed == 3
    before = snapshot_tree(backup)

    second = ir.apply_rotation(storage, OLD, NEW, backup)

    assert second.changed == 0
    assert second.skipped == 3
    assert second.backup_dir == backup
    assert "completed rotation was recognized" in second.report
    assert snapshot_tree(backup) == before


def test_repeat_apply_refuses_to_overwrite_completed_backup(tmp_path):
    """F4: new work with the same completed backup is refused, not silently merged."""
    storage = tmp_path / "storage"
    make_session(storage)
    backup = tmp_path / "backup"
    ir.apply_rotation(storage, OLD, NEW, backup)
    new_session_id, _ = make_session(storage)
    new_session_dir = storage / "sessions" / new_session_id
    before_backup = snapshot_tree(backup)
    before_session = signature_snapshot(new_session_dir)

    with pytest.raises(ir.ConfigError) as raised:
        ir.apply_rotation(storage, OLD, NEW, backup)

    assert "overwrite the original verified backup" in str(raised.value)
    assert snapshot_tree(backup) == before_backup
    assert signature_snapshot(new_session_dir) == before_session


def test_completed_backup_with_unexpected_entry_is_refused(tmp_path):
    """F9: a completed backup with an extra root entry is refused, not reused."""
    storage = tmp_path / "storage"
    make_session(storage)
    backup = tmp_path / "backup"
    ir.apply_rotation(storage, OLD, NEW, backup)
    (backup / "unexpected.txt").write_text("x", encoding="utf-8")

    with pytest.raises(ir.ConfigError):
        ir.apply_rotation(storage, OLD, NEW, backup)


def test_forced_mid_apply_failure_preserves_partial_journal(tmp_path, monkeypatch):
    """F8: a forced mid-apply failure reports the exact count and preserves state."""
    storage = tmp_path / "storage"
    session_id, _ = make_session(storage)
    session_dir = storage / "sessions" / session_id
    data_before = {
        name: hashlib.sha256((session_dir / name).read_bytes()).hexdigest()
        for name in ir.ARTIFACT_NAMES
    }
    backup = tmp_path / "backup"
    real_write = ir._atomic_write_signature
    calls = {"count": 0}

    def flaky_write(sig_path, text, sessions):
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("simulated mid-apply failure")
        return real_write(sig_path, text, sessions)

    monkeypatch.setattr(ir, "_atomic_write_signature", flaky_write)
    with pytest.raises(ir.PartialApplyError) as raised:
        ir.apply_rotation(storage, OLD, NEW, backup)

    assert "1 of 3" in str(raised.value)
    journal = json.loads((backup / ir.APPLY_JOURNAL).read_text(encoding="utf-8"))
    assert journal["complete"] is False
    statuses = [entry["status"] for entry in journal["entries"]]
    assert statuses.count("completed") == 1
    assert statuses.count("failed") == 1
    assert statuses.count("pending") == 1
    assert (backup / ir.BACKUP_MANIFEST).exists()
    for name in ir.ARTIFACT_NAMES:
        assert hashlib.sha256((session_dir / name).read_bytes()).hexdigest() == data_before[name]
    # The process lock was released despite the failure.
    with ir.maintenance_lock(storage):
        pass


def test_manifest_failure_does_not_mask_successful_rotation(
    tmp_path, monkeypatch, capsys
):
    """F7: an optional report failure after apply is a warning, not a failed rotation."""
    storage = tmp_path / "storage"
    session_id, _ = make_session(storage)
    session_dir = storage / "sessions" / session_id
    _set_cli_env(monkeypatch, storage)
    monkeypatch.setenv("DOCUMIND_NEW_KEY", NEW)
    backup = tmp_path / "backup"

    def boom(*args, **kwargs):
        raise ir.ConfigError("simulated report failure")

    monkeypatch.setattr(ir, "write_manifest", boom)
    rc = ir.main(
        [
            "--apply",
            "--backup-dir",
            str(backup),
            "--new-key-env",
            "DOCUMIND_NEW_KEY",
            "--manifest",
            str(tmp_path / "manifest.json"),
        ]
    )

    assert rc == 0
    output = capsys.readouterr().out
    assert "Signatures changed: 3" in output
    assert "Report warning" in output
    assert "rotation itself succeeded" in output
    assert (backup / ir.APPLY_JOURNAL).exists()
    for name in ir.ARTIFACT_NAMES:
        assert (session_dir / f"{name}.sig").read_text(
            encoding="utf-8"
        ).strip() == ir.hmac_file(session_dir / name, NEW.encode("utf-8"))


def test_rollback_rejects_changed_current_data(tmp_path):
    """Rollback must refuse when a data file changed after the backup was made."""
    storage, session_id, session_dir, backup, originals = applied_fixture(tmp_path)
    (session_dir / "documents.json").write_bytes(b"changed-after-apply")
    current = signature_snapshot(session_dir)
    with pytest.raises(ir.ConfigError):
        ir.rollback(storage, OLD, backup)
    assert signature_snapshot(session_dir) == current


def test_rollback_leaves_pre_existing_new_key_signatures(tmp_path):
    """F13: rollback restores only its backup and does not claim a universal old state."""
    storage = tmp_path / "storage"
    rotated_id, _ = make_session(storage)
    rotated_dir = storage / "sessions" / rotated_id
    rotated_originals = signature_snapshot(rotated_dir)
    backup = tmp_path / "backup"
    ir.apply_rotation(storage, OLD, NEW, backup)

    pre_id, _ = make_session(storage, key=NEW)
    pre_dir = storage / "sessions" / pre_id
    pre_before = signature_snapshot(pre_dir)

    result = ir.rollback(storage, OLD, backup)

    assert result.restored == 3
    assert signature_snapshot(rotated_dir) == rotated_originals
    assert signature_snapshot(pre_dir) == pre_before
    assert "does not establish a universal old-key state" in result.report
    assert "left untouched" in result.report


@pytest.mark.parametrize("kind", ["file", "dir"])
def test_rollback_refuses_unexpected_backup_entries(tmp_path, kind):
    """F9: unexpected files and directories anywhere in the backup block rollback."""
    storage, session_id, session_dir, backup, originals = applied_fixture(tmp_path)
    case = tmp_path / f"case-{kind}"
    shutil.copytree(backup, case)
    if kind == "file":
        (case / "unexpected.txt").write_text("x", encoding="utf-8")
    else:
        (case / "unexpected-dir").mkdir()
    current = signature_snapshot(session_dir)
    with pytest.raises(ir.ConfigError):
        ir.rollback(storage, OLD, case)
    assert signature_snapshot(session_dir) == current


def _fake_tty(monkeypatch):
    monkeypatch.setattr(
        ir.sys,
        "stdin",
        type("FakeTTY", (), {"isatty": staticmethod(lambda: True)})(),
    )


def test_prompt_for_key_accepts_non_ascii(monkeypatch):
    """F10: non-ASCII key entry must not raise TypeError in compare_digest."""
    value = "κλειδί-" + "λ" * 32
    answers = iter([value, value])
    _fake_tty(monkeypatch)
    monkeypatch.setattr(ir.getpass, "getpass", lambda prompt="": next(answers))
    assert ir._prompt_for_key("old") == value


def test_prompt_for_key_rejects_mismatched_non_ascii(monkeypatch):
    """F10: mismatched non-ASCII entry is a safe key error, not a TypeError."""
    answers = iter(["κλειδί-" + "λ" * 32, "κλειδί-" + "μ" * 32])
    _fake_tty(monkeypatch)
    monkeypatch.setattr(ir.getpass, "getpass", lambda prompt="": next(answers))
    with pytest.raises(ir.KeyConfigurationError):
        ir._prompt_for_key("old")


def test_cli_accepts_non_ascii_key_from_env(tmp_path, monkeypatch, capsys):
    """F10: non-ASCII keys work end-to-end and are never printed."""
    key = "κλειδί-" + "λ" * 32
    storage = tmp_path / "storage"
    make_session(storage, key=key)
    _set_cli_env(monkeypatch, storage, key=key)
    assert ir.main([]) == 0
    output = capsys.readouterr().out
    assert key not in output


def test_cli_unexpected_error_uses_documented_exit_code(
    tmp_path, monkeypatch, capsys
):
    """F11: an unexpected exception is reported safely with exit code 2."""
    storage = tmp_path / "storage"
    make_session(storage)
    _set_cli_env(monkeypatch, storage)

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(ir, "dry_run", boom)
    assert ir.main([]) == 2
    error = capsys.readouterr().err
    assert "Unexpected error (RuntimeError)" in error
    assert OLD not in error


def test_cli_lock_contention_returns_lock_exit_code(tmp_path, monkeypatch, capsys):
    """F3/F11: lock contention is a distinct, documented exit code and writes nothing."""
    storage = tmp_path / "storage"
    make_session(storage)
    _set_cli_env(monkeypatch, storage)
    monkeypatch.setenv("DOCUMIND_NEW_KEY", NEW)
    backup = tmp_path / "backup"
    with ir.maintenance_lock(storage):
        rc = ir.main(
            [
                "--apply",
                "--backup-dir",
                str(backup),
                "--new-key-env",
                "DOCUMIND_NEW_KEY",
            ]
        )
    assert rc == 5
    assert "maintenance lock" in capsys.readouterr().err
    assert not backup.exists()


def test_key_normalization_matches_server(monkeypatch):
    """F5: the tool's normalisation is byte-for-byte the server's key."""
    from app.security import integrity

    value = "  " + "κλειδί-" + "λ" * 32 + "  "
    monkeypatch.setenv("INDEX_SIGNING_KEY", value)
    get_settings.cache_clear()
    assert integrity.key_status() == "configured"
    assert integrity.get_signing_key() == ir.validate_key_text(value, "old")
