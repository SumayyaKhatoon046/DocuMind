"""Task 1 (H-01): owner-scoped multi-session documents and chat, with fail-closed indexes.

All storage is a per-test temporary directory; Gemini embeddings and text are faked, so no
network, credential or real project storage is touched.
"""
import uuid

import numpy as np
import pytest

from app.config import get_settings
from app.rag import vector_store
from app.schemas import DocumentOut, DocumentStatus
from app.security.signed_io import write_signed
from app.services import chat as chat_service
from app.services.documents import _save_registry
from app.services.paths import chunks_path, index_path, registry_path, upload_path
from app.storage.artifacts import LocalArtifactStore
from tests.helpers import PDF_MIME, make_pdf

PASSWORD = "CorrectHorseBatteryStaple42"
JWT_SECRET = "jwt-test-secret-" + "j" * 48

ALPHA = "Alpha policy: employees get 25 days of paid leave every year. " * 3
BETA = "Beta policy: remote work needs written manager approval. " * 3
PDF_ALPHA = make_pdf([ALPHA])
PDF_BETA = make_pdf([BETA])


class FakeEmailSender:
    def __init__(self):
        self.verification_tokens = []

    def send_verification(self, email, token, settings):
        self.verification_tokens.append((email, token))
        return True

    def send_password_reset(self, email, token, settings):
        return True


@pytest.fixture
def api(make_api):
    def _make(**env):
        defaults = {
            "JWT_SECRET": JWT_SECRET,
            "MIN_RELEVANCE_SCORE": "-1",
            "TOP_K": "5",
        }
        defaults.update({k.upper(): str(v) for k, v in env.items()})
        client = make_api(**defaults)
        client.app.state.email_sender = FakeEmailSender()
        return client

    return _make


@pytest.fixture
def storage(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("INDEX_SIGNING_KEY", "k" * 48)
    monkeypatch.setenv("EMBEDDING_DIMENSIONS", "8")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def auth_post(client, path, **body):
    token = client.cookies.get("documind_csrf")
    headers = {"X-CSRF-Token": token} if token else {}
    return client.post(path, headers=headers, json=body)


def bootstrap(client, email, password=PASSWORD):
    if not client.cookies.get("documind_csrf"):
        client.get("/auth/csrf")
    signup = auth_post(client, "/auth/signup", email=email, password=password)
    assert signup.status_code == 201, signup.text
    verification_token = client.app.state.email_sender.verification_tokens[-1][1]
    verified = auth_post(client, "/auth/verify-email", token=verification_token)
    assert verified.status_code == 200, verified.text
    return login(client, email, password)


def login(client, email, password=PASSWORD):
    if not client.cookies.get("documind_csrf"):
        client.get("/auth/csrf")
    response = auth_post(client, "/auth/login", email=email, password=password)
    assert response.status_code == 200, response.text
    return response.json()


def session_headers(session):
    return {
        "Authorization": f"Bearer {session['access_token']}",
        "X-Session-ID": session["session_id"],
    }


def csrf_headers(client, session):
    return {**session_headers(session), "X-CSRF-Token": client.cookies.get("documind_csrf")}


def upload(client, session, name="a.pdf", pdf=PDF_ALPHA):
    response = client.post(
        "/documents/upload",
        headers=session_headers(session),
        files=[("files", (name, pdf, PDF_MIME))],
    )
    assert response.status_code == 201, response.text
    return response.json()["documents"][0]["document_id"]


def ask(client, session, question="What is the leave policy?"):
    return client.post(
        "/chat", headers=session_headers(session), json={"question": question}
    )


def assert_error(response, status, code):
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"error"}
    assert body["error"]["code"] == code
    assert body["error"]["message"]


def chunk_text(session_id, document_id, page=None):
    return next(
        chunk.text
        for chunk in vector_store.list_chunks(session_id, document_id)
        if page in (None, chunk.page_number)
    )


def _doc(document_id, status=DocumentStatus.READY, filename="a.pdf"):
    return DocumentOut(
        document_id=document_id,
        filename=filename,
        file_type="pdf",
        size_bytes=9,
        status=status,
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:00+00:00",
    )


# ------------------------------------------------------- documents follow the owner
def test_documents_are_listed_and_read_across_login_sessions(api):
    client = api()
    first = bootstrap(client, "multisession@example.com")
    second = login(client, "multisession@example.com")
    document_id = upload(client, first)

    listing = client.get("/documents", headers=session_headers(second))
    assert listing.status_code == 200
    assert document_id in {doc["document_id"] for doc in listing.json()["documents"]}

    detail = client.get(f"/documents/{document_id}", headers=session_headers(second))
    assert detail.status_code == 200
    assert detail.json()["document"]["document_id"] == document_id

    status = client.get(
        f"/documents/{document_id}/status", headers=session_headers(second)
    )
    assert status.status_code == 200
    assert status.json()["document_id"] == document_id


def test_delete_uses_the_original_owning_session_and_spares_other_sessions(api):
    client = api()
    first = bootstrap(client, "two-sessions@example.com")
    second = login(client, "two-sessions@example.com")

    older = upload(client, first, name="older.pdf", pdf=PDF_ALPHA)
    newer = upload(client, second, name="newer.pdf", pdf=PDF_BETA)

    deleted = client.delete(f"/documents/{older}", headers=session_headers(second))
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["document_id"] == older

    # The older document's artifacts lived under the first login session and are gone.
    assert upload_path(first["session_id"], older, "pdf").exists() is False
    assert client.get(f"/documents/{older}", headers=session_headers(second)).status_code == 404

    # The document uploaded in the second session is untouched.
    assert upload_path(second["session_id"], newer, "pdf").exists() is True
    assert client.get(f"/documents/{newer}", headers=session_headers(second)).status_code == 200


def test_another_user_cannot_list_get_or_delete_owned_documents(api):
    client = api()
    alice = bootstrap(client, "multi-alice@example.com")
    bob = bootstrap(client, "multi-bob@example.com")
    document_id = upload(client, alice)

    listing = client.get("/documents", headers=session_headers(bob))
    assert listing.status_code == 200
    assert document_id not in {doc["document_id"] for doc in listing.json()["documents"]}
    assert client.get(f"/documents/{document_id}", headers=session_headers(bob)).status_code == 404
    assert client.delete(f"/documents/{document_id}", headers=session_headers(bob)).status_code == 404
    assert client.get(f"/documents/{document_id}", headers=session_headers(alice)).status_code == 200


def test_chat_merges_ready_documents_from_every_owned_session(api, fake_query, fake_llm):
    client = api()
    first = bootstrap(client, "chat-sessions@example.com")
    second = login(client, "chat-sessions@example.com")

    alpha_id = upload(client, first, name="alpha.pdf", pdf=PDF_ALPHA)
    beta_id = upload(client, second, name="beta.pdf", pdf=PDF_BETA)

    fake_query.aim_at(chunk_text(first["session_id"], alpha_id, page=1))
    fake_llm.reply = "Employees get 25 days."
    alpha_answer = ask(client, second)
    assert alpha_answer.status_code == 200, alpha_answer.text
    alpha_sources = alpha_answer.json()["sources"]
    assert alpha_sources[0]["document_id"] == alpha_id
    assert alpha_sources[0]["document_name"] == "alpha.pdf"
    assert alpha_sources[0]["page"] == 1
    assert "Alpha policy" in alpha_sources[0]["snippet"]

    fake_query.aim_at(chunk_text(second["session_id"], beta_id, page=1))
    fake_llm.reply = "Manager approval is needed."
    beta_answer = ask(client, second)
    assert beta_answer.status_code == 200, beta_answer.text
    beta_sources = beta_answer.json()["sources"]
    assert beta_sources[0]["document_id"] == beta_id
    assert beta_sources[0]["document_name"] == "beta.pdf"
    assert beta_sources[0]["page"] == 1
    assert "Beta policy" in beta_sources[0]["snippet"]

    # Both Gemini calls were made from the second session's credential.
    assert fake_query.questions and len(fake_llm.messages) == 2


def test_account_deletion_is_possible_after_cross_session_cleanup(api):
    client = api()
    first = bootstrap(client, "cleanup@example.com")
    second = login(client, "cleanup@example.com")
    document_id = upload(client, first)

    assert client.delete(f"/documents/{document_id}", headers=session_headers(second)).status_code == 200

    response = client.post(
        "/auth/account/delete",
        headers=csrf_headers(client, second),
        json={"password": PASSWORD},
    )
    assert response.status_code == 200, response.text
    # Account deletion clears the CSRF cookie too; re-fetch before the next POST.
    client.get("/auth/csrf")
    assert auth_post(
        client, "/auth/login", email="cleanup@example.com", password=PASSWORD
    ).status_code == 401


def test_anonymous_callers_stay_scoped_to_their_own_session(api, new_session):
    client = api()
    session_a, headers_a = new_session()
    _, headers_b = new_session()
    document_id = client.post(
        "/documents/upload",
        headers=headers_a,
        files=[("files", ("a.pdf", PDF_ALPHA, PDF_MIME))],
    ).json()["documents"][0]["document_id"]

    assert document_id in {
        doc["document_id"]
        for doc in client.get("/documents", headers=headers_a).json()["documents"]
    }
    assert client.get("/documents", headers=headers_b).json()["documents"] == []
    assert client.get(f"/documents/{document_id}", headers=headers_b).status_code == 404

    chat = client.post("/chat", headers=headers_b, json={"question": "What is the policy?"})
    assert chat.status_code == 409 and chat.json()["error"]["code"] == "NO_DOCUMENTS"
    assert vector_store.list_chunks(session_a, document_id)


def test_load_ready_ignores_registry_entries_not_owned(storage):
    session_id = str(uuid.uuid4())
    owned = _doc(str(uuid.uuid4()), filename="owned.pdf")
    extra = _doc(str(uuid.uuid4()), filename="other-user.pdf")
    _save_registry(session_id, [owned, extra])

    ready, everything = chat_service._load_ready(
        {session_id: {owned.document_id}},
        user_id="user-1",
        artifact_store=LocalArtifactStore(),
    )

    assert set(ready) == {owned.document_id}
    assert [doc.document_id for doc in everything] == [owned.document_id]


# ------------------------------------------------------- required-index fail-closed (M1)
def _owned_ready_document(client, email="index@example.com"):
    session = bootstrap(client, email)
    document_id = upload(client, session)
    assert client.get(
        f"/documents/{document_id}/status", headers=session_headers(session)
    ).json()["status"] == "ready"
    return session, document_id


def test_missing_registry_fails_closed_without_an_answer(api, fake_query, fake_llm):
    client = api()
    session, _ = _owned_ready_document(client)
    registry_path(session["session_id"]).unlink()

    response = ask(client, session)
    assert_error(response, 503, "SEARCH_UNAVAILABLE")
    assert "temporarily unavailable" in response.json()["error"]["message"].lower()
    assert fake_llm.messages == []


def test_corrupt_registry_fails_closed_without_an_answer(api, fake_query, fake_llm):
    client = api()
    session, _ = _owned_ready_document(client)
    # A valid signature over unparseable JSON: read_signed succeeds, json.loads fails.
    write_signed(registry_path(session["session_id"]), b"{not valid json")

    response = ask(client, session)
    assert_error(response, 503, "SEARCH_UNAVAILABLE")
    assert fake_llm.messages == []


def test_expected_document_missing_from_registry_fails_closed(api, fake_query, fake_llm):
    client = api()
    session, _ = _owned_ready_document(client)
    _save_registry(session["session_id"], [])  # valid, signed, but the owned row is gone

    response = ask(client, session)
    assert_error(response, 503, "SEARCH_UNAVAILABLE")
    assert fake_llm.messages == []


def test_one_broken_owned_session_fails_the_merged_chat_closed(api, fake_query, fake_llm):
    """A healthy session must not produce a partial answer when another owned one is broken."""
    client = api()
    first = bootstrap(client, "merged-broken@example.com")
    second = login(client, "merged-broken@example.com")

    first_document = upload(client, first, name="alpha.pdf", pdf=PDF_ALPHA)
    second_document = upload(client, second, name="beta.pdf", pdf=PDF_BETA)
    for session, document_id in ((first, first_document), (second, second_document)):
        assert client.get(
            f"/documents/{document_id}/status", headers=session_headers(session)
        ).json()["status"] == "ready"

    # Only the second login session's registry is damaged; the first is still readable.
    registry_path(second["session_id"]).unlink()

    response = ask(client, second)
    assert_error(response, 503, "SEARCH_UNAVAILABLE")
    assert fake_llm.messages == []


def test_missing_index_fails_closed_without_an_answer(api, fake_query, fake_llm):
    client = api()
    session, _ = _owned_ready_document(client)
    index_path(session["session_id"]).unlink()
    chunks_path(session["session_id"]).unlink()

    response = ask(client, session)
    assert_error(response, 503, "SEARCH_UNAVAILABLE")
    assert fake_llm.messages == []


def test_empty_index_fails_closed_without_an_answer(api, fake_query, fake_llm, monkeypatch):
    client = api()
    session, _ = _owned_ready_document(client)

    def empty_store(_session_id):
        return type("EmptyStore", (), {"index": type("Index", (), {"ntotal": 0})()})()

    monkeypatch.setattr(vector_store, "load_for_search", empty_store)

    response = ask(client, session)
    assert_error(response, 503, "SEARCH_UNAVAILABLE")
    assert fake_llm.messages == []


def test_unloadable_index_fails_closed_without_an_answer(api, fake_query, fake_llm):
    client = api()
    session, _ = _owned_ready_document(client)
    index_path(session["session_id"]).write_bytes(b"not a faiss index")

    response = ask(client, session)
    assert_error(response, 503, "SEARCH_UNAVAILABLE")
    assert fake_llm.messages == []


def test_embedding_dimension_mismatch_fails_closed_without_an_answer(api, fake_query, fake_llm):
    client = api()
    session, _ = _owned_ready_document(client)

    # The saved index uses 8 dimensions (make_api default); the query uses 3.
    import app.rag.embeddings as embeddings

    original = embeddings.embed_query
    embeddings.embed_query = lambda _question: np.zeros(3, dtype=np.float32)
    try:
        response = ask(client, session)
    finally:
        embeddings.embed_query = original

    assert_error(response, 503, "SEARCH_UNAVAILABLE")
    assert fake_llm.messages == []
