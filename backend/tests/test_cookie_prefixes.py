"""Task 6: secure production cookie prefixes with a safe legacy transition.

Production uses ``__Secure-documind_refresh`` (narrow Path, Secure, HttpOnly) and
``__Host-documind_csrf`` (Path=/, Secure, readable, no Domain). Development keeps the
unprefixed names over plain HTTP. During the transition the old names are still accepted,
the prefixed name wins when both exist, and issuing/logout clears the stale name.
"""
import asyncio
import uuid

from app.auth import service, tokens
from app.auth.repository import MemoryAuthRepository, UserRecord, iso, utcnow
from app.config import Settings, get_settings
from app.services.document_repo import MemoryDocumentRepository

PASSWORD = "CorrectHorseBatteryStaple42"
JWT_SECRET = "jwt-test-secret-" + "j" * 48
PROD_ENV = dict(
    JWT_SECRET=JWT_SECRET,
    APP_ENV="production",
    DATABASE_URL="postgresql://user:pass@localhost:5432/documind?sslmode=disable",
    EMAIL_PROVIDER="resend",
    RESEND_API_KEY="re_test_key_not_real",
    EMAIL_FROM="DocuMind <noreply@example.com>",
    EMAIL_VERIFICATION_BASE_URL="https://app.example.com/verify-email",
    PASSWORD_RESET_BASE_URL="https://app.example.com/reset-password",
    ALLOWED_ORIGINS="https://app.example.com",
    REFRESH_COOKIE_PATH="/api/auth",
)


def _prod_client(make_api):
    client = make_api(**PROD_ENV)
    client.app.state.auth_repository = MemoryAuthRepository()
    return client


def _set_cookie_header(response, name):
    prefix = name.lower() + "="
    for header in response.headers.get_list("set-cookie"):
        if header.lower().startswith(prefix):
            return header
    return None


def _all_set_cookie_headers(response, name):
    prefix = name.lower() + "="
    return [h for h in response.headers.get_list("set-cookie") if h.lower().startswith(prefix)]


def _repo(client):
    repository = getattr(client.app.state, "auth_repository", None)
    if repository is None:
        repository = MemoryAuthRepository()
        client.app.state.auth_repository = repository
    return repository


def _install_csrf(client, name=None):
    """GET /auth/csrf, then place a sendable copy of the value in the cookie jar."""
    name = name or tokens.csrf_cookie_name(get_settings())
    response = client.get("/auth/csrf")
    header = _set_cookie_header(response, name)
    assert header, response.headers.get_list("set-cookie")
    value = header.split(";", 1)[0].split("=", 1)[1]
    # The Secure Set-Cookie is stored under the test host but is not sent over http, and
    # mixing it with a manually-set copy makes httpx raise CookieConflict. Keep one copy.
    client.cookies.clear()
    client.cookies.set(name, value, path="/")
    return value, response


def _auth_headers(client):
    value = client.cookies.get(tokens.csrf_cookie_name(get_settings()))
    return {"X-CSRF-Token": value} if value else {}


def _seed_verified_user(client, email, password=PASSWORD):
    repo = _repo(client)
    now = utcnow()
    user = UserRecord(
        id=str(uuid.uuid4()),
        email=email,
        password_hash=asyncio.run(service._hash_password(password)),
        email_verified_at=iso(now),
        created_at=iso(now),
    )
    asyncio.run(repo.create_user(user))
    return user


def _service_login(client, email, password=PASSWORD):
    return asyncio.run(service.login(_repo(client), get_settings(), email, password))


# ------------------------------------------------------------------ production attributes
def test_production_refresh_cookie_uses_secure_prefix_and_narrow_path(make_api):
    client = _prod_client(make_api)
    _seed_verified_user(client, "prod-refresh@example.com")
    _install_csrf(client)

    r = client.post(
        "/auth/login",
        headers=_auth_headers(client),
        json={"email": "prod-refresh@example.com", "password": PASSWORD},
    )
    assert r.status_code == 200, r.text

    header = _set_cookie_header(r, tokens.SECURE_REFRESH_COOKIE)
    assert header, r.headers.get_list("set-cookie")
    lower = header.lower()
    assert tokens.SECURE_REFRESH_COOKIE.startswith("__Secure-")
    assert "secure" in lower
    assert "httponly" in lower
    assert "samesite=lax" in lower
    assert "path=/api/auth" in lower  # narrow refresh path retained
    assert "max-age=" in lower
    assert "domain=" not in lower

    # The old unprefixed refresh cookie is only ever cleared here, never set.
    legacy = _all_set_cookie_headers(r, tokens.REFRESH_COOKIE)
    for cleared in legacy:
        assert "max-age=0" in cleared.lower()
        assert "path=/api/auth" in cleared.lower()


def test_production_csrf_cookie_uses_host_prefix_path_and_no_domain(make_api):
    client = _prod_client(make_api)
    response = client.get("/auth/csrf")

    header = _set_cookie_header(response, tokens.HOST_CSRF_COOKIE)
    assert header, response.headers.get_list("set-cookie")
    lower = header.lower()
    assert tokens.HOST_CSRF_COOKIE.startswith("__Host-")
    assert "path=/" in lower
    assert "secure" in lower
    assert "samesite=lax" in lower
    assert "httponly" not in lower  # JavaScript must read the double-submit value
    assert "domain=" not in lower  # __Host- forbids a Domain attribute

    legacy = _all_set_cookie_headers(response, tokens.CSRF_COOKIE)
    assert legacy, response.headers.get_list("set-cookie")
    for cleared in legacy:
        assert "max-age=0" in cleared.lower()
        assert "path=/" in cleared.lower()


def test_development_keeps_unprefixed_cookies_without_secure(make_api):
    client = make_api(JWT_SECRET=JWT_SECRET)
    _seed_verified_user(client, "dev-cookies@example.com")
    csrf_value, response = _install_csrf(client)

    csrf_header = _set_cookie_header(response, tokens.CSRF_COOKIE)
    assert csrf_header and "secure" not in csrf_header.lower()
    assert csrf_header.startswith(f"{tokens.CSRF_COOKIE}=")
    assert _set_cookie_header(response, tokens.HOST_CSRF_COOKIE) is None

    r = client.post(
        "/auth/login",
        headers={"X-CSRF-Token": csrf_value},
        json={"email": "dev-cookies@example.com", "password": PASSWORD},
    )
    assert r.status_code == 200, r.text
    refresh_header = _set_cookie_header(r, tokens.REFRESH_COOKIE)
    assert refresh_header and "secure" not in refresh_header.lower()
    assert _set_cookie_header(r, tokens.SECURE_REFRESH_COOKIE) is None


# -------------------------------------------------------------------- name preference
def test_cookie_name_helpers_and_preference():
    prod = Settings(_env_file=None, app_env="production", jwt_secret=JWT_SECRET)
    dev = Settings(_env_file=None, app_env="development", jwt_secret=JWT_SECRET)

    assert tokens.refresh_cookie_name(prod) == "__Secure-documind_refresh"
    assert tokens.csrf_cookie_name(prod) == "__Host-documind_csrf"
    assert tokens.refresh_cookie_name(dev) == "documind_refresh"
    assert tokens.csrf_cookie_name(dev) == "documind_csrf"

    both = {tokens.HOST_CSRF_COOKIE: "new", tokens.CSRF_COOKIE: "old"}
    assert tokens.read_preferred_cookie(both, tokens.CSRF_COOKIE_NAMES) == "new"
    # An empty prefixed value does not mask a usable legacy value.
    assert tokens.read_preferred_cookie(
        {tokens.HOST_CSRF_COOKIE: "", tokens.CSRF_COOKIE: "old"}, tokens.CSRF_COOKIE_NAMES
    ) == "old"
    # Unrelated cookies are never accepted as a substitute.
    assert tokens.read_preferred_cookie({"other": "x"}, tokens.CSRF_COOKIE_NAMES) is None


# -------------------------------------------------------------- legacy transition flow
def test_refresh_prefers_the_prefixed_cookie_when_both_exist(make_api):
    client = _prod_client(make_api)
    _seed_verified_user(client, "both-cookies@example.com")
    old = _service_login(client, "both-cookies@example.com")
    new = _service_login(client, "both-cookies@example.com")
    _install_csrf(client)

    # Same path so httpx sends both to the (unprefixed) test route.
    client.cookies.set(tokens.SECURE_REFRESH_COOKIE, new.refresh_token, path="/")
    client.cookies.set(tokens.REFRESH_COOKIE, old.refresh_token, path="/")

    r = client.post("/auth/refresh", headers=_auth_headers(client))
    assert r.status_code == 200, r.text
    assert r.json()["session_id"] == new.session_id

    # The response rotates into the prefixed name and clears the legacy name.
    rotated = _set_cookie_header(r, tokens.SECURE_REFRESH_COOKIE)
    assert rotated and "max-age=0" not in rotated.lower()
    cleared = _all_set_cookie_headers(r, tokens.REFRESH_COOKIE)
    assert cleared and all("max-age=0" in h.lower() for h in cleared)


def test_legacy_refresh_cookie_still_works_during_transition(make_api):
    client = _prod_client(make_api)
    _seed_verified_user(client, "legacy-refresh@example.com")
    legacy = _service_login(client, "legacy-refresh@example.com")
    _install_csrf(client)

    client.cookies.set(tokens.REFRESH_COOKIE, legacy.refresh_token, path="/")

    r = client.post("/auth/refresh", headers=_auth_headers(client))
    assert r.status_code == 200, r.text
    assert r.json()["session_id"] == legacy.session_id
    assert _set_cookie_header(r, tokens.SECURE_REFRESH_COOKIE)


def test_csrf_validation_stays_enforced_and_accepts_the_legacy_cookie(make_api):
    client = _prod_client(make_api)
    _seed_verified_user(client, "csrf-transition@example.com")

    # No CSRF at all is still rejected.
    assert client.post("/auth/logout").json()["error"]["code"] == "CSRF_FAILED"

    # A legacy unprefixed CSRF cookie + matching header is still accepted when it is the
    # only CSRF cookie present (the real transition case).
    value, _ = _install_csrf(client)
    client.cookies.pop(tokens.HOST_CSRF_COOKIE, None)
    client.cookies.set(tokens.CSRF_COOKIE, value, path="/")
    ok = client.post("/auth/logout", headers={"X-CSRF-Token": value})
    assert ok.status_code == 200, ok.text

    # When both exist the prefixed value wins; a header matching only the legacy value fails.
    new_value, _ = _install_csrf(client)
    client.cookies.set(tokens.CSRF_COOKIE, "legacy-value", path="/")
    rejected = client.post("/auth/logout", headers={"X-CSRF-Token": "legacy-value"})
    assert rejected.status_code == 403
    assert rejected.json()["error"]["code"] == "CSRF_FAILED"
    assert client.post("/auth/logout", headers={"X-CSRF-Token": new_value}).status_code == 200

    # A wrong header for the prefixed cookie is refused too.
    assert client.post("/auth/logout", headers={"X-CSRF-Token": "wrong"}).status_code == 403


def _cookie_attrs(header):
    parts = [part.strip() for part in header.split(";")]
    attrs = {"name": parts[0].split("=", 1)[0]}
    for part in parts[1:]:
        if not part:
            continue
        if "=" in part:
            key, value = part.split("=", 1)
            attrs[key.strip().lower()] = value.strip()
        else:
            attrs[part.lower()] = True
    return attrs


def _assert_all_auth_cookies_cleared(response, *, secure):
    expected_paths = {
        tokens.SECURE_REFRESH_COOKIE: "/api/auth",  # original narrow refresh Path
        tokens.REFRESH_COOKIE: "/api/auth",
        tokens.HOST_CSRF_COOKIE: "/",  # __Host- requires Path=/ and no Domain
        tokens.CSRF_COOKIE: "/",
    }
    for name, expected_path in expected_paths.items():
        headers = _all_set_cookie_headers(response, name)
        assert headers, (name, response.headers.get_list("set-cookie"))
        for header in headers:
            attrs = _cookie_attrs(header)
            assert attrs["max-age"] == "0", header
            assert attrs["path"] == expected_path, header
            assert bool(attrs.get("secure")) is secure, header
            assert "domain" not in attrs, header
    # Cleanup must never touch a cookie outside the four known auth names.
    emitted = {_cookie_attrs(h)["name"] for h in response.headers.get_list("set-cookie")}
    assert emitted <= set(expected_paths)


def test_logout_clears_all_four_auth_cookie_names(make_api):
    client = _prod_client(make_api)
    _install_csrf(client)
    client.cookies.set(tokens.SECURE_REFRESH_COOKIE, "new-value", path="/")
    client.cookies.set(tokens.REFRESH_COOKIE, "old-value", path="/")

    r = client.post("/auth/logout", headers=_auth_headers(client))
    assert r.status_code == 200, r.text
    _assert_all_auth_cookies_cleared(r, secure=True)


def test_account_delete_clears_all_four_auth_cookie_names(make_api):
    client = _prod_client(make_api)
    # Hermetic: production would build a Postgres repository; never contact a database.
    client.app.state.document_repository = MemoryDocumentRepository()
    _seed_verified_user(client, "delete-cookies@example.com")
    _install_csrf(client)
    login = client.post(
        "/auth/login",
        headers=_auth_headers(client),
        json={"email": "delete-cookies@example.com", "password": PASSWORD},
    )
    assert login.status_code == 200, login.text
    access_token = login.json()["access_token"]

    client.cookies.set(tokens.SECURE_REFRESH_COOKIE, "new-value", path="/")
    client.cookies.set(tokens.REFRESH_COOKIE, "old-value", path="/")

    headers = {"Authorization": f"Bearer {access_token}", **_auth_headers(client)}
    r = client.post("/auth/account/delete", headers=headers, json={"password": PASSWORD})
    assert r.status_code == 200, r.text
    _assert_all_auth_cookies_cleared(r, secure=True)


def test_development_logout_clears_all_four_cookies_without_secure(make_api):
    client = make_api(JWT_SECRET=JWT_SECRET, REFRESH_COOKIE_PATH="/api/auth")
    _seed_verified_user(client, "dev-logout-cookies@example.com")
    csrf_value, _ = _install_csrf(client, name=tokens.CSRF_COOKIE)
    login = client.post(
        "/auth/login",
        headers={"X-CSRF-Token": csrf_value},
        json={"email": "dev-logout-cookies@example.com", "password": PASSWORD},
    )
    assert login.status_code == 200, login.text

    r = client.post("/auth/logout", headers={"X-CSRF-Token": csrf_value})
    assert r.status_code == 200, r.text
    _assert_all_auth_cookies_cleared(r, secure=False)
