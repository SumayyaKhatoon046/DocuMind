"""Deterministic generation-vs-deletion concurrency tests (the F1 race).

Gemini is never called: both embeddings and generation are faked. Threads are used only to
hold the synchronous activity lease while the async deletion polls the gate.
"""
import asyncio
import threading

import pytest

from app.errors import AppError
from app.services import chat as chat_service
from app.services.deletion import delete_owned_document
from app.services.locks import get_scope_gate
from app.rag import vector_store
from tests.helpers import PDF_MIME, make_pdf

PDF = make_pdf(["Alpha policy: employees get 25 days of paid leave every year. " * 3])


def _upload(client, headers):
    r = client.post("/documents/upload", headers=headers, files=[("files", ("a.pdf", PDF, PDF_MIME))])
    assert r.status_code == 201, r.text
    return r.json()["documents"][0]["document_id"]


def test_deletion_waits_for_the_whole_generation(make_api, new_session, fake_query, fake_llm, monkeypatch):
    client = make_api(MIN_RELEVANCE_SCORE="-1")
    sid, headers = new_session()
    doc_id = _upload(client, headers)
    fake_query.aim_at(vector_store.list_chunks(sid, doc_id)[0].text)

    entered = threading.Event()
    release = threading.Event()

    def blocking_generate(question, chunks):
        entered.set()
        assert release.wait(5), "the test never released generation"
        return "Employees get 25 days of leave."

    monkeypatch.setattr("app.rag.generation.generate_answer", blocking_generate)

    repository = client.app.state.document_repository
    artifacts = client.app.state.artifact_store
    outcome: dict[str, object] = {}

    def run_chat() -> None:
        try:
            outcome["response"] = chat_service.answer_question(
                sid, "What is the leave policy?", user_id=None, artifact_store=artifacts
            )
        except BaseException as exc:  # noqa: BLE001 - the assertion below reports it
            outcome["error"] = exc

    chat_thread = threading.Thread(target=run_chat)
    chat_thread.start()
    assert entered.wait(5), "generation never started"

    async def scenario():
        task = asyncio.create_task(
            delete_owned_document(sid, doc_id, None, repository, artifacts)
        )
        # While generation is blocked, the activity lease must keep the deleter waiting.
        await asyncio.sleep(0.1)
        assert not task.done(), "deletion ran while the chat still held the lease"
        release.set()
        return await asyncio.wait_for(task, 10)

    deleted_id = asyncio.run(scenario())
    chat_thread.join(5)
    assert not chat_thread.is_alive()
    assert "error" not in outcome, outcome.get("error")
    assert outcome["response"].sources[0].document_id == doc_id
    assert deleted_id == doc_id
    assert client.get(f"/documents/{doc_id}", headers=headers).status_code == 404
    gate = get_scope_gate(sid)
    assert gate.reader_count == 0 and gate.has_writer is False


def test_generation_failure_releases_the_lease_before_deletion(
    make_api, new_session, fake_query, fake_llm, monkeypatch
):
    client = make_api(MIN_RELEVANCE_SCORE="-1")
    sid, headers = new_session()
    doc_id = _upload(client, headers)
    fake_query.aim_at(vector_store.list_chunks(sid, doc_id)[0].text)

    def boom(question, chunks):
        raise RuntimeError("fake generation failure")

    monkeypatch.setattr("app.rag.generation.generate_answer", boom)
    repository = client.app.state.document_repository
    artifacts = client.app.state.artifact_store

    with pytest.raises(RuntimeError):
        chat_service.answer_question(sid, "q", user_id=None, artifact_store=artifacts)

    gate = get_scope_gate(sid)
    assert gate.reader_count == 0

    deleted_id = asyncio.run(
        delete_owned_document(sid, doc_id, None, repository, artifacts)
    )
    assert deleted_id == doc_id
    assert client.get(f"/documents/{doc_id}", headers=headers).status_code == 404


def test_deletion_times_out_without_mutating(make_api, new_session):
    client = make_api(DELETE_BARRIER_TIMEOUT_SECONDS="0.05")
    sid, headers = new_session()
    doc_id = _upload(client, headers)
    repository = client.app.state.document_repository
    artifacts = client.app.state.artifact_store
    gate = get_scope_gate(sid)

    gate.acquire_activity()
    try:
        with pytest.raises(AppError) as exc:
            asyncio.run(delete_owned_document(sid, doc_id, None, repository, artifacts))
        assert exc.value.status_code == 409
        assert exc.value.code == "DOCUMENT_BUSY"
    finally:
        gate.release_activity()

    assert gate.waiting_count == 0
    assert gate.has_writer is False
    assert client.get(f"/documents/{doc_id}", headers=headers).status_code == 200
