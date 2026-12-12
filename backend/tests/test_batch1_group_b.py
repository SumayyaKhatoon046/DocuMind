"""Regression tests for Batch 1 Group B (Tasks 6-10)."""
from pathlib import Path
from uuid import uuid4

import httpx

from app.config import Settings
from app.services.document_repo import DocumentRecord
from app.services.paths import registry_path
from app.storage.r2 import R2Client


def _csrf_headers(client):
    if not client.cookies.get("documind_csrf"):
        client.get("/auth/csrf")
    return {"X-CSRF-Token": client.cookies.get("documind_csrf")}


class _FakeEmailSender:
    def __init__(self):
        self.verification_tokens = []

    def send_verification(self, email, token, settings):
        self.verification_tokens.append((email, token))
        return True

    def send_password_reset(self, email, token, settings):
        return True


def _bootstrap(client, email: str, password: str = "CorrectHorseBatteryStaple42"):
    headers = _csrf_headers(client)
    r = client.post("/auth/signup", headers=headers, json={"email": email, "password": password})
    assert r.status_code == 201, r.text
    token = client.app.state.email_sender.verification_tokens[-1][1]
    assert client.post("/auth/verify-email", headers=headers, json={"token": token}).status_code == 200
    login = client.post("/auth/login", headers=headers, json={"email": email, "password": password})
    assert login.status_code == 200, login.text
    return login.json()


def test_task6_purge_recovers_corrupt_historical_session_without_touching_healthy(make_api, monkeypatch):
    client = make_api(JWT_SECRET="jwt-test-secret-" + "j" * 48)
    client.app.state.email_sender = _FakeEmailSender()
    s = _bootstrap(client, "recover@example.com")
    headers = {"Authorization": f"Bearer {s['access_token']}", "X-Session-ID": s["session_id"]}
    assert client.get("/documents", headers=headers).status_code == 200

    # Seed a broken historical session in the DB with no local registry/index.
    old_sid = str(uuid4())
    old_did = str(uuid4())
    import asyncio
    repo = client.app.state.document_repository
    asyncio.run(
        repo.create(
            DocumentRecord(
                document_id=old_did,
                session_id=old_sid,
                user_id=s["user"]["id"],
                filename="lost.pdf",
                file_type="pdf",
                size_bytes=50,
                object_key=f"{s['user']['id']}/{old_did}/upload.pdf",
                status="ready",
                created_at="2026-12-10T00:00:00+00:00",
            )
        )
    )

    # /chat fails closed with 503 SEARCH_UNAVAILABLE while broken historical session exists.
    chat_before = client.post("/chat", headers=headers, json={"question": "test"})
    assert chat_before.status_code == 503
    assert chat_before.json()["error"]["code"] == "SEARCH_UNAVAILABLE"

    # Normal DELETE fails closed (404/503), but owner-authorized purge removes the unrecoverable row.
    purge = client.delete(f"/documents/{old_did}/purge", headers=headers)
    assert purge.status_code == 200 and purge.json()["deleted"] is True

    # Now /chat is no longer blocked by the corrupt historical session.
    chat_after = client.post("/chat", headers=headers, json={"question": "test"})
    assert chat_after.status_code == 409
    assert chat_after.json()["error"]["code"] == "NO_DOCUMENTS"


def test_task6_purge_denies_non_owner(make_api):
    client = make_api(JWT_SECRET="jwt-test-secret-" + "j" * 48)
    client.app.state.email_sender = _FakeEmailSender()
    owner = _bootstrap(client, "owner-purge@example.com")
    other = _bootstrap(client, "other-purge@example.com")
    assert client.get(
        "/documents",
        headers={"Authorization": f"Bearer {owner['access_token']}", "X-Session-ID": owner["session_id"]},
    ).status_code == 200

    did = str(uuid4())
    import asyncio
    asyncio.run(
        client.app.state.document_repository.create(
            DocumentRecord(
                document_id=did,
                session_id=owner["session_id"],
                user_id=owner["user"]["id"],
                filename="secret.pdf",
                file_type="pdf",
                size_bytes=50,
                object_key=f"{owner['user']['id']}/{did}/upload.pdf",
                status="ready",
                created_at="2026-12-10T00:00:00+00:00",
            )
        )
    )
    r = client.delete(
        f"/documents/{did}/purge",
        headers={"Authorization": f"Bearer {other['access_token']}", "X-Session-ID": other["session_id"]},
    )
    assert r.status_code == 404


def test_task7_r2_client_retries_transient_get_and_delete(monkeypatch):
    monkeypatch.setattr("app.storage.r2.time.sleep", lambda _s: None)
    calls = {"GET": 0, "DELETE": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls[request.method] += 1
        if calls[request.method] < 2:
            return httpx.Response(503, content=b"unavailable")
        if request.method == "GET":
            return httpx.Response(200, content=b"ok-bytes")
        return httpx.Response(204)

    settings = Settings(
        r2_access_key_id="ak",
        r2_secret_access_key="sk",
        r2_bucket="bucket",
        r2_endpoint="https://s3.filebase.io",
    )
    client = R2Client(settings, client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert client.get("u/d/upload.pdf") == b"ok-bytes"
    assert calls["GET"] == 2
    client.delete("u/d/upload.pdf")
    assert calls["DELETE"] == 2
