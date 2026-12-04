"""M1: sensitive API responses must never be cached by a browser or shared cache."""
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.errors import register_error_handlers
from app.security.cache_control import NoStoreMiddleware, is_sensitive_path


def test_sensitive_path_matching_is_segment_aware():
    assert is_sensitive_path("/auth")
    assert is_sensitive_path("/auth/login")
    assert is_sensitive_path("/documents")
    assert is_sensitive_path("/documents/abc/status")
    assert is_sensitive_path("/chat")
    assert not is_sensitive_path("/health")
    assert not is_sensitive_path("/ready")
    # A prefix must be a whole path segment, not just a string prefix.
    assert not is_sensitive_path("/authorization")
    assert not is_sensitive_path("/chatter")


def test_auth_success_has_no_store(make_api):
    client = make_api()
    r = client.get("/auth/csrf")
    assert r.status_code == 200
    assert r.headers.get("cache-control") == "no-store"


def test_documents_list_has_no_store(make_api, new_session):
    client, (_, headers) = make_api(), new_session()
    r = client.get("/documents", headers=headers)
    assert r.status_code == 200
    assert r.headers.get("cache-control") == "no-store"


def test_chat_error_has_no_store(make_api, new_session):
    client, (_, headers) = make_api(), new_session()
    r = client.post("/chat", headers=headers, json={"question": "hello?"})
    assert r.status_code == 409
    assert r.headers.get("cache-control") == "no-store"


def test_app_error_has_no_store(make_api):
    client = make_api()
    client.get("/auth/csrf")
    token = client.cookies.get("documind_csrf")
    r = client.post("/auth/login", headers={"X-CSRF-Token": token}, json={})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "INVALID_EMAIL"
    assert r.headers.get("cache-control") == "no-store"


def test_validation_error_has_no_store(make_api):
    client = make_api()
    client.get("/auth/csrf")
    token = client.cookies.get("documind_csrf")
    r = client.post(
        "/auth/login",
        headers={"X-CSRF-Token": token, "Content-Type": "application/json"},
        content=b"not json",
    )
    assert r.status_code == 422
    assert r.headers.get("cache-control") == "no-store"


def test_payload_too_large_has_no_store(make_api):
    client = make_api()
    client.get("/auth/csrf")
    token = client.cookies.get("documind_csrf")
    r = client.post(
        "/auth/login",
        headers={"X-CSRF-Token": token, "Content-Type": "application/json"},
        content=b"x" * 20_000,  # /auth/login has a 16 KB body limit
    )
    assert r.status_code == 413
    assert r.headers.get("cache-control") == "no-store"


def test_not_found_on_auth_path_has_no_store(make_api):
    client = make_api()
    r = client.get("/auth/does-not-exist")
    assert r.status_code == 404
    assert r.headers.get("cache-control") == "no-store"


def test_health_and_ready_are_not_marked_no_store(make_api):
    client = make_api()
    health = client.get("/health")
    assert health.status_code == 200
    assert health.headers.get("cache-control") != "no-store"
    ready = client.get("/ready")
    # /ready may be 200 or 503 in a test environment; either way it must stay cacheable.
    assert ready.headers.get("cache-control") != "no-store"


def test_unhandled_500_has_no_store():
    """Starlette's outer ServerErrorMiddleware bypasses user middleware; errors.py covers it."""
    app = FastAPI()
    register_error_handlers(app)
    app.add_middleware(NoStoreMiddleware)

    @app.get("/auth/boom")
    def boom():
        raise RuntimeError("boom")

    client = TestClient(app, raise_server_exceptions=False)
    r = client.get("/auth/boom")
    assert r.status_code == 500
    assert r.headers.get("cache-control") == "no-store"
