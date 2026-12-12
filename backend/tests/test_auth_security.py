"""Batch 5 security regressions: JWT claims, session ownership and cross-user access.

Existing tests in test_auth.py already cover signup/login, wrong passwords, refresh
rotation/reuse, CSRF, rate limits and the session-header mismatch. These add the missing
claim-level and per-document ownership cases without duplicating them.
"""
from datetime import datetime, timedelta, timezone

import jwt
import pytest

from app.auth import tokens

JWT_SECRET = "jwt-test-secret-" + "j" * 48
PASSWORD = "CorrectHorseBatteryStaple42"


class FakeEmailSender:
    def __init__(self):
        self.verification_tokens = []

    def send_verification(self, email, token, settings):
        self.verification_tokens.append((email, token))
        return True

    def send_password_reset(self, email, token, settings):
        return True


@pytest.fixture
def auth_api(make_api):
    def _make(**env):
        defaults = {"JWT_SECRET": JWT_SECRET}
        defaults.update({k.upper(): str(v) for k, v in env.items()})
        client = make_api(**defaults)
        client.app.state.email_sender = FakeEmailSender()
        return client

    return _make


def _now() -> datetime:
    return datetime.now(timezone.utc)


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
    login = auth_post(client, "/auth/login", email=email, password=password)
    assert login.status_code == 200, login.text
    return login.json()


def bearer(session):
    return {"Authorization": f"Bearer {session['access_token']}"}


def session_headers(session):
    return {**bearer(session), "X-Session-ID": session["session_id"]}


def make_token(user_id, session_id, *, algorithm="HS256", **overrides):
    now = _now()
    payload = {
        "sub": user_id,
        "sid": session_id,
        "typ": "access",
        "iss": tokens.JWT_ISSUER,
        "aud": tokens.JWT_AUDIENCE,
        "iat": now,
        "nbf": now,
        "exp": now + timedelta(minutes=15),
        "jti": "batch5-test",
    }
    payload.update(overrides)
    return jwt.encode(payload, JWT_SECRET, algorithm=algorithm)


# --------------------------------------------------------------------------- JWT claims
def test_wrong_algorithm_is_rejected(auth_api):
    client = auth_api()
    session = bootstrap(client, "alg@example.com")
    forged = make_token(
        session["user"]["id"], session["session_id"], algorithm="HS512"
    )

    r = client.get("/auth/me", headers={"Authorization": f"Bearer {forged}"})

    assert r.status_code == 401 and r.json()["error"]["code"] == "INVALID_ACCESS_TOKEN"


def test_wrong_token_type_is_rejected(auth_api):
    client = auth_api()
    session = bootstrap(client, "typ@example.com")
    forged = make_token(session["user"]["id"], session["session_id"], typ="refresh")

    r = client.get("/auth/me", headers={"Authorization": f"Bearer {forged}"})

    assert r.status_code == 401 and r.json()["error"]["code"] == "INVALID_ACCESS_TOKEN"


@pytest.mark.parametrize(
    "overrides",
    [{"iss": "someone-else"}, {"aud": "someone-else"}],
    ids=["wrong-issuer", "wrong-audience"],
)
def test_wrong_issuer_or_audience_is_rejected(auth_api, overrides):
    client = auth_api()
    session = bootstrap(client, "iss@example.com")
    forged = make_token(session["user"]["id"], session["session_id"], **overrides)

    r = client.get("/auth/me", headers={"Authorization": f"Bearer {forged}"})

    assert r.status_code == 401 and r.json()["error"]["code"] == "INVALID_ACCESS_TOKEN"


@pytest.mark.parametrize("claim", ["sub", "sid"], ids=["sub", "sid"])
def test_non_canonical_identifiers_are_rejected(auth_api, claim):
    client = auth_api()
    session = bootstrap(client, "uuid@example.com")
    values = {"sub": session["user"]["id"], "sid": session["session_id"]}
    # uuid.UUID accepts braces, but the canonical string does not contain them.
    values[claim] = "{" + values[claim] + "}"
    forged = make_token(values["sub"], values["sid"])

    r = client.get("/auth/me", headers={"Authorization": f"Bearer {forged}"})

    assert r.status_code == 401 and r.json()["error"]["code"] == "INVALID_ACCESS_TOKEN"


def test_validly_signed_token_with_another_users_session_is_rejected(auth_api):
    client = auth_api()
    alice = bootstrap(client, "alice-claims@example.com")
    bob = bootstrap(client, "bob-claims@example.com")
    # Correctly signed, but the session belongs to Bob while sub claims Alice.
    forged = make_token(alice["user"]["id"], bob["session_id"])

    r = client.get("/auth/me", headers={"Authorization": f"Bearer {forged}"})

    assert r.status_code == 401 and r.json()["error"]["code"] == "SESSION_EXPIRED"


# --------------------------------------------------------------------------- ownership
def test_access_token_is_rejected_after_logout(auth_api):
    client = auth_api()
    session = bootstrap(client, "logout-access@example.com")
    assert client.get("/auth/me", headers=bearer(session)).status_code == 200

    assert auth_post(client, "/auth/logout").status_code == 200

    r = client.get("/auth/me", headers=bearer(session))
    assert r.status_code == 401 and r.json()["error"]["code"] == "SESSION_EXPIRED"


def test_authenticated_user_cannot_reach_another_users_document(auth_api):
    from tests.helpers import PDF_MIME, make_pdf

    client = auth_api()
    alice = bootstrap(client, "alice-docs@example.com")
    bob = bootstrap(client, "bob-docs@example.com")
    uploaded = client.post(
        "/documents/upload",
        headers=session_headers(bob),
        files=[("files", ("b.pdf", make_pdf(["Bob private text. " * 5]), PDF_MIME))],
    )
    assert uploaded.status_code == 201, uploaded.text
    document_id = uploaded.json()["documents"][0]["document_id"]

    # Alice has a valid token and her own session: she still cannot see Bob's document.
    listing = client.get("/documents", headers=session_headers(alice))
    assert listing.status_code == 200
    assert document_id not in {doc["document_id"] for doc in listing.json()["documents"]}
    assert client.get(f"/documents/{document_id}", headers=session_headers(alice)).status_code == 404
    assert client.get(f"/documents/{document_id}/status", headers=session_headers(alice)).status_code == 404
    assert client.delete(f"/documents/{document_id}", headers=session_headers(alice)).status_code == 404
    chat = client.post(
        "/chat", headers=session_headers(alice), json={"question": "What is in Bob's file?"}
    )
    assert chat.status_code == 409 and chat.json()["error"]["code"] == "NO_DOCUMENTS"

    # Bob's own access is unaffected.
    assert client.get(f"/documents/{document_id}", headers=session_headers(bob)).status_code == 200
    assert client.delete(f"/documents/{document_id}", headers=session_headers(bob)).status_code == 200


# --------------------------------------------------------------------------- /auth/me race
def test_me_returns_401_when_user_vanishes_after_dependency(auth_api, monkeypatch):
    client = auth_api()
    session = bootstrap(client, "vanish@example.com")
    repo = client.app.state.auth_repository
    original = repo.get_user_by_id
    calls = 0

    async def vanish_after_dependency(user_id):
        nonlocal calls
        calls += 1
        if calls == 1:  # dependency resolution still sees the user
            return await original(user_id)
        return None  # the route's own lookup sees it gone

    monkeypatch.setattr(repo, "get_user_by_id", vanish_after_dependency)

    r = client.get("/auth/me", headers=bearer(session))

    assert calls == 2
    assert r.status_code == 401 and r.json()["error"]["code"] == "SESSION_EXPIRED"
