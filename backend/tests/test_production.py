"""Phase 4: production mode, startup checks, logging, rate limits, CORS and error leakage.

No test here needs a real Gemini key, the internet or a browser.
"""
import json
import logging
import re
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.config import Settings, get_settings
from app.errors import AppError
from app.logging_config import JsonFormatter, configure_logging, scrub
from app.security.rate_limit import RateLimiter
from app.startup_checks import (
    find_production_problems,
    find_production_warnings,
    run_startup_checks,
)
from tests.helpers import PDF_MIME, make_pdf

GOOD_KEY = "k" * 48
GOOD_ORIGIN = "https://documind-demo.vercel.app"


@pytest.fixture
def prod_env(monkeypatch, tmp_path):
    """A complete, valid production configuration (all in environment variables)."""
    values = {
        "APP_ENV": "production",
        "INDEX_SIGNING_KEY": GOOD_KEY,
        "GOOGLE_API_KEY": "test-key-not-real",
        "ALLOWED_ORIGINS": GOOD_ORIGIN,
        "STORAGE_DIR": str(tmp_path),
        "EMBEDDING_DIMENSIONS": "8",
        # Day 2: fake values are enough for startup checks; no connection is made here.
        "DATABASE_URL": "postgresql://user:pass@ep-example-pooler.example.com:5432/documind?sslmode=require",
        # Required for migrations: direct (non-pooler) Neon endpoint.
        "DATABASE_URL_DIRECT": "postgresql://user:pass@direct.example.com:5432/documind?sslmode=require",
        "JWT_SECRET": "j" * 48,
        "EMAIL_PROVIDER": "resend",
        "RESEND_API_KEY": "re_test_key_not_real",
        "EMAIL_FROM": "DocuMind <noreply@example.com>",
        "EMAIL_VERIFICATION_BASE_URL": f"{GOOD_ORIGIN}/verify-email",
        "PASSWORD_RESET_BASE_URL": f"{GOOD_ORIGIN}/reset-password",
        # Day 3: production cannot rely on ephemeral local disk.
        "STORAGE_BACKEND": "r2",
        "R2_ACCOUNT_ID": "account",
        "R2_ACCESS_KEY_ID": "access-key-not-real",
        "R2_SECRET_ACCESS_KEY": "secret-not-real",
        "R2_BUCKET": "documind-bucket",
        "R2_ENDPOINT": "https://account.r2.cloudflarestorage.com",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    yield monkeypatch
    get_settings.cache_clear()


def fresh_settings() -> Settings:
    """Read ONLY the environment (never a developer's local backend/.env file)."""
    return Settings(_env_file=None)


# ------------------------------------------------------------------------------ APP_ENV
def test_app_env_defaults_to_development(monkeypatch):
    monkeypatch.delenv("APP_ENV", raising=False)
    s = fresh_settings()
    assert s.app_env == "development" and not s.is_production


def test_app_env_is_case_insensitive(monkeypatch):
    monkeypatch.setenv("APP_ENV", " Production ")
    assert fresh_settings().is_production


def test_unknown_app_env_is_rejected(monkeypatch):
    monkeypatch.setenv("APP_ENV", "prod")  # a typo must never silently mean "development"
    with pytest.raises(ValidationError):
        fresh_settings()


def test_unknown_log_level_is_rejected(monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "LOUD")
    with pytest.raises(ValidationError):
        fresh_settings()


# ------------------------------------------------------------------------------ startup checks
def test_good_production_config_has_no_problems(prod_env):
    assert find_production_problems(fresh_settings()) == []
    run_startup_checks(fresh_settings())  # must not raise


@pytest.mark.parametrize(
    "name,value,expected",
    [
        ("INDEX_SIGNING_KEY", "", "INDEX_SIGNING_KEY"),
        ("INDEX_SIGNING_KEY", "REPLACE_WITH_OUTPUT_OF_THE_GENERATE_COMMAND", "INDEX_SIGNING_KEY"),
        ("INDEX_SIGNING_KEY", "too-short", "INDEX_SIGNING_KEY"),
        ("GOOGLE_API_KEY", "", "GOOGLE_API_KEY"),
        ("GOOGLE_API_KEY", "REPLACE_WITH_YOUR_GEMINI_API_KEY", "GOOGLE_API_KEY"),
        ("GEMINI_TEXT_MODEL", "  ", "GEMINI_TEXT_MODEL"),
        ("ALLOWED_ORIGINS", "*", "never allowed|not allowed"),
        ("ALLOWED_ORIGINS", f"{GOOD_ORIGIN},*", "not allowed"),
        ("ALLOWED_ORIGINS", "https://*.vercel.app", "not allowed"),
        ("ALLOWED_ORIGINS", "http://my-site.example.com", "https://"),
        ("ALLOWED_ORIGINS", f"{GOOD_ORIGIN}/app", "plain origin"),
        ("ALLOWED_ORIGINS", "my-site.example.com", "plain origin"),
        ("ALLOWED_ORIGINS", "https://<vercel-domain>", "plain origin"),
    ],
)
def test_production_refuses_bad_settings(prod_env, name, value, expected):
    prod_env.setenv(name, value)
    problems = find_production_problems(fresh_settings())
    assert any(re.search(expected, p) for p in problems), problems
    with pytest.raises(RuntimeError) as exc:
        run_startup_checks(fresh_settings())
    assert "will not start" in str(exc.value)


@pytest.mark.parametrize(
    "name,value,expected",
    [
        ("DATABASE_URL", "", "DATABASE_URL"),
        ("DATABASE_URL", "REPLACE_WITH_CONNECTION_STRING", "DATABASE_URL"),
        (
            "DATABASE_URL",
            "postgresql://USER:PASSWORD@HOST:5432/DATABASE?sslmode=require",
            "DATABASE_URL",
        ),
        ("JWT_SECRET", "", "JWT_SECRET"),
        ("JWT_SECRET", "short", "JWT_SECRET"),
        ("EMAIL_PROVIDER", "", "EMAIL_PROVIDER"),
        ("EMAIL_VERIFICATION_BASE_URL", "http://my-site.example.com/verify", "https://"),
        ("PASSWORD_RESET_BASE_URL", "http://my-site.example.com/reset", "https://"),
    ],
)
def test_production_requires_auth_configuration(prod_env, name, value, expected):
    prod_env.setenv(name, value)
    problems = find_production_problems(fresh_settings())
    assert any(expected in p for p in problems), problems
    with pytest.raises(RuntimeError, match="will not start"):
        run_startup_checks(fresh_settings())


def test_production_requires_credentials_for_the_chosen_email_provider(prod_env):
    prod_env.setenv("EMAIL_PROVIDER", "smtp")
    prod_env.delenv("RESEND_API_KEY")
    problems = find_production_problems(fresh_settings())
    assert any("SMTP_HOST" in p for p in problems), problems
    assert any("SMTP_FROM" in p for p in problems), problems


def test_production_rejects_smtp_without_starttls(prod_env):
    prod_env.setenv("EMAIL_PROVIDER", "smtp")
    prod_env.setenv("SMTP_HOST", "smtp.example.com")
    prod_env.setenv("SMTP_FROM", "DocuMind <noreply@example.com>")
    prod_env.setenv("SMTP_USE_TLS", "false")
    problems = find_production_problems(fresh_settings())
    assert any("SMTP_USE_TLS" in p for p in problems), problems
    with pytest.raises(RuntimeError, match="SMTP_USE_TLS"):
        run_startup_checks(fresh_settings())


def test_multi_worker_configuration_fails_production_startup(prod_env):
    prod_env.setenv("WEB_CONCURRENCY", "2")
    problems = find_production_problems(fresh_settings())
    assert any("Multi-worker" in p for p in problems), problems
    with pytest.raises(RuntimeError, match="Multi-worker"):
        run_startup_checks(fresh_settings())



def test_production_requires_allowed_origins_to_be_set_explicitly(prod_env):
    prod_env.delenv("ALLOWED_ORIGINS")  # the built-in default is the local dev URL
    assert any("ALLOWED_ORIGINS is not set" in p for p in find_production_problems(fresh_settings()))


def test_production_allows_localhost_alongside_a_real_origin(prod_env):
    prod_env.setenv("ALLOWED_ORIGINS", f"http://localhost:5173,{GOOD_ORIGIN}")
    assert find_production_problems(fresh_settings()) == []


def test_production_allows_bracketed_ipv6_localhost(prod_env):
    prod_env.setenv("ALLOWED_ORIGINS", f"http://[::1]:5173,{GOOD_ORIGIN}")
    assert find_production_problems(fresh_settings()) == []


def test_all_problems_are_reported_together(prod_env):
    prod_env.setenv("INDEX_SIGNING_KEY", "")
    prod_env.setenv("GOOGLE_API_KEY", "")
    with pytest.raises(RuntimeError) as exc:
        run_startup_checks(fresh_settings())
    assert "INDEX_SIGNING_KEY" in str(exc.value) and "GOOGLE_API_KEY" in str(exc.value)


def test_unwritable_storage_is_a_startup_problem(prod_env, tmp_path):
    blocker = tmp_path / "a-file-not-a-folder"
    blocker.write_text("x")
    prod_env.setenv("STORAGE_DIR", str(blocker / "sub"))
    assert any("storage folder" in p for p in find_production_problems(fresh_settings()))


def test_development_only_warns(monkeypatch, caplog):
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("INDEX_SIGNING_KEY", "")
    monkeypatch.setenv("GOOGLE_API_KEY", "")
    with caplog.at_level(logging.WARNING, logger="documind"):
        run_startup_checks(fresh_settings())  # no exception
    assert "INDEX_SIGNING_KEY" in caplog.text and "GOOGLE_API_KEY" in caplog.text


def test_server_refuses_to_start_in_production_with_missing_secret(prod_env):
    prod_env.setenv("INDEX_SIGNING_KEY", "")
    get_settings.cache_clear()
    from app.main import create_app

    with pytest.raises(RuntimeError, match="INDEX_SIGNING_KEY"):
        with TestClient(create_app()):  # entering the block runs the startup code
            pass


def test_server_starts_in_production_with_good_config(prod_env):
    from app.main import create_app

    with TestClient(create_app()) as client:
        r = client.get("/health")
    assert r.status_code == 200 and r.json()["index_integrity"] == "configured"


def test_lifespan_drain_timeout_closes_pools_and_still_raises(prod_env, monkeypatch):
    """Task 11: when tracked workers do not drain within the bound, lifespan
    still closes both repository pools (finally path) and only then raises --
    shutdown failure is reported, never silently swallowed, and connections
    are not leaked on the timeout path either."""
    import app.main as main_module
    from app.main import create_app

    closed: list[int] = []

    class FakeRepo:
        async def close(self):
            closed.append(1)

    class FakeRegistry:
        def start(self):
            pass

        def begin_shutdown(self):
            pass

        async def drain(self, timeout):
            return False

    monkeypatch.setattr(main_module, "get_worker_registry", lambda: FakeRegistry())
    monkeypatch.setattr(main_module, "build_repository", lambda settings: FakeRepo())
    monkeypatch.setattr(
        main_module, "build_document_repository", lambda settings: FakeRepo()
    )
    monkeypatch.setattr(main_module, "build_email_sender", lambda settings: object())

    with pytest.raises(RuntimeError, match="did not drain"):
        with TestClient(create_app()) as client:
            assert client.get("/health").status_code == 200
    assert closed == [1, 1]


def test_production_allows_local_storage_backend(prod_env):
    """Approved free-tier mode: temporary local storage is allowed, with a warning."""
    prod_env.setenv("STORAGE_BACKEND", "local")
    settings = fresh_settings()
    problems = find_production_problems(settings)
    assert not any("STORAGE_BACKEND=local" in p for p in problems), problems
    warnings = find_production_warnings(settings)
    assert any("temporary disk" in w for w in warnings), warnings


def test_production_local_storage_warning_is_logged(prod_env, caplog):
    prod_env.setenv("STORAGE_BACKEND", "local")
    with caplog.at_level(logging.WARNING, logger="documind"):
        run_startup_checks(fresh_settings())  # must not raise
    assert "temporary disk" in caplog.text
    assert "re-upload" in caplog.text


def test_production_local_storage_builds_local_artifact_store(prod_env):
    prod_env.setenv("STORAGE_BACKEND", "local")
    from app.storage.artifacts import LocalArtifactStore, build_artifact_store

    assert isinstance(build_artifact_store(fresh_settings()), LocalArtifactStore)


def test_server_starts_in_production_with_local_storage(prod_env):
    prod_env.setenv("STORAGE_BACKEND", "local")
    get_settings.cache_clear()
    from app.main import create_app

    with TestClient(create_app()) as client:
        r = client.get("/health")
    assert r.status_code == 200 and r.json()["index_integrity"] == "configured"


def test_ready_endpoint_reports_not_ready_on_db_failure(make_client, monkeypatch):
    client = make_client()

    class BrokenRepo:
        async def ping(self):
            raise RuntimeError("db down")

    client.app.state.auth_repository = BrokenRepo()
    client.app.state.document_repository = BrokenRepo()
    r = client.get("/ready")
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "NOT_READY"


# ------------------------------------------------------------------------------ docs, CORS
def test_interactive_docs_are_off_in_production_and_on_in_development(prod_env):
    from app.main import create_app

    prod = TestClient(create_app())
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert prod.get(path).status_code == 404

    prod_env.setenv("APP_ENV", "development")
    get_settings.cache_clear()
    dev = TestClient(create_app())
    assert dev.get("/docs").status_code == 200 and dev.get("/openapi.json").status_code == 200


def test_cors_preflight_allows_session_header_for_configured_origin_only(prod_env):
    from app.main import create_app

    client = TestClient(create_app())
    ask = {
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type,x-session-id",
    }
    ok = client.options("/chat", headers={"Origin": GOOD_ORIGIN, **ask})
    assert ok.status_code == 200
    assert ok.headers["access-control-allow-origin"] == GOOD_ORIGIN  # the exact origin, never "*"
    assert "x-session-id" in ok.headers["access-control-allow-headers"].lower()

    bad = client.options("/chat", headers={"Origin": "https://evil.example", **ask})
    assert bad.status_code == 400 and "access-control-allow-origin" not in bad.headers


def test_413_responses_still_carry_cors_headers(prod_env):
    from app.main import create_app

    client = TestClient(create_app())
    r = client.post(
        "/chat",
        headers={"Origin": GOOD_ORIGIN, "X-Session-ID": "6f0f7a3a-7f3a-4f3a-8f3a-6f0f7a3a7f3a"},
        content=b"x" * 60_000,
    )
    assert r.status_code == 413
    assert r.headers["access-control-allow-origin"] == GOOD_ORIGIN


# ------------------------------------------------------------------------------ error leakage
def test_unexpected_errors_return_a_generic_message_and_log_the_details(make_api, new_session, monkeypatch, caplog):
    client = make_api()
    _, h = new_session()

    def explode(*_a, **_k):
        raise RuntimeError("secret-internal-detail at /srv/internal/path.py")

    monkeypatch.setattr("app.services.chat.answer_question", explode)
    quiet = TestClient(client.app, raise_server_exceptions=False)
    with caplog.at_level(logging.ERROR, logger="documind"):
        r = quiet.post("/chat", headers=h, json={"question": "hello?"})
    assert r.status_code == 500
    assert r.json() == {"error": {"code": "INTERNAL_ERROR", "message": "Something went wrong on the server."}}
    for leak in ("secret-internal-detail", "/srv/internal", "Traceback", "RuntimeError"):
        assert leak not in r.text
    assert "secret-internal-detail" in caplog.text  # the details ARE logged, on the server


# ------------------------------------------------------------------------------ session id
@pytest.mark.parametrize(
    "value,code",
    [
        (None, "MISSING_SESSION_ID"),
        ("", "MISSING_SESSION_ID"),
        ("not-a-uuid", "INVALID_SESSION_ID"),
        ("../../etc/passwd", "INVALID_SESSION_ID"),
        ("6f0f7a3a-7f3a-1f3a-8f3a-6f0f7a3a7f3a", "INVALID_SESSION_ID"),  # a UUID, but v1
    ],
)
@pytest.mark.parametrize("method,path", [("get", "/documents"), ("post", "/chat"), ("post", "/documents/upload")])
def test_every_protected_route_rejects_bad_session_ids(make_api, method, path, value, code):
    client = make_api()
    headers = {} if value is None else {"X-Session-ID": value}
    r = getattr(client, method)(path, headers=headers)
    assert r.status_code == 400 and r.json()["error"]["code"] == code


# ------------------------------------------------------------------------------ rate limits
def _ask(client, headers):
    return client.post("/chat", headers=headers, json={"question": "anything?"})


def test_chat_is_limited_per_session(make_api, new_session):
    client = make_api(CHAT_RATE_LIMIT_PER_MINUTE=2)
    _, a = new_session()
    _, b = new_session()
    assert _ask(client, a).status_code == 409  # no documents yet: allowed through, then refused
    assert _ask(client, a).status_code == 409
    r = _ask(client, a)
    assert r.status_code == 429 and r.json()["error"]["code"] == "RATE_LIMITED"
    assert "too quickly" in r.json()["error"]["message"] and "2 per minute" in r.json()["error"]["message"]
    assert _ask(client, b).status_code == 409  # another session is not affected


def test_all_sessions_share_one_ceiling(make_api, new_session):
    client = make_api(GLOBAL_AI_RATE_LIMIT_PER_MINUTE=3)
    for _ in range(3):
        assert _ask(client, new_session()[1]).status_code == 409
    r = _ask(client, new_session()[1])  # a brand-new session ID cannot dodge the ceiling
    assert r.status_code == 429 and "busy" in r.json()["error"]["message"]


def test_uploads_count_against_the_shared_ceiling(make_api, new_session):
    client = make_api(GLOBAL_AI_RATE_LIMIT_PER_MINUTE=1)
    assert _ask(client, new_session()[1]).status_code == 409
    pdf = make_pdf(["hello world " * 20])
    r = client.post(
        "/documents/upload", headers=new_session()[1], files=[("files", ("a.pdf", pdf, PDF_MIME))]
    )
    assert r.status_code == 429 and r.json()["error"]["code"] == "RATE_LIMITED"


def test_a_blocked_session_does_not_use_up_the_shared_ceiling(make_api, new_session):
    client = make_api(CHAT_RATE_LIMIT_PER_MINUTE=1, GLOBAL_AI_RATE_LIMIT_PER_MINUTE=3)
    _, noisy = new_session()
    assert _ask(client, noisy).status_code == 409  # uses 1 of the 3 shared slots
    for _ in range(5):
        assert _ask(client, noisy).status_code == 429  # blocked by its OWN limit: uses none
    assert _ask(client, new_session()[1]).status_code == 409  # shared slot 2
    assert _ask(client, new_session()[1]).status_code == 409  # shared slot 3
    assert _ask(client, new_session()[1]).status_code == 429  # shared ceiling reached


def test_invalid_rate_limit_settings_are_rejected(monkeypatch):
    monkeypatch.setenv("CHAT_RATE_LIMIT_PER_MINUTE", "0")
    with pytest.raises(ValidationError):
        fresh_settings()


def test_invalid_global_auth_rate_limit_is_rejected(monkeypatch):
    monkeypatch.setenv("AUTH_GLOBAL_RATE_LIMIT_PER_MINUTE", "0")
    with pytest.raises(ValidationError):
        fresh_settings()


def test_limiter_default_message_is_unchanged():
    limiter = RateLimiter(1, 60)
    limiter.check("a")
    with pytest.raises(AppError) as exc:
        limiter.check("a")
    assert exc.value.status_code == 429 and exc.value.code == "RATE_LIMITED"
    assert exc.value.message == "Too many uploads. Please wait a minute and try again (limit: 1 per minute)."


def test_limiter_forgets_old_keys():
    limiter = RateLimiter(5, window_seconds=0.001)
    for i in range(499):
        limiter.check(f"session-{i}")
    time.sleep(0.02)
    limiter.check("latest")  # the 500th check triggers the cleanup
    assert list(limiter._hits) == ["latest"]


# ------------------------------------------------------------------------------ logging
def test_json_formatter_writes_one_valid_json_object_per_line():
    record = logging.LogRecord("documind", logging.WARNING, __file__, 1, "Document %s failed: %s", ("abc", "X"), None)
    entry = json.loads(JsonFormatter().format(record))
    assert entry["level"] == "WARNING" and entry["logger"] == "documind"
    assert entry["message"] == "Document abc failed: X" and "time" in entry


def test_secrets_are_scrubbed_from_log_lines_and_tracebacks(monkeypatch, capsys):
    api_key = "AIza-this-is-a-very-secret-api-key-123"
    signing = "signing-secret-" + "z" * 40
    jwt_secret = "jwt-secret-" + "j" * 40
    resend_key = "re_" + "r" * 32
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("GOOGLE_API_KEY", api_key)
    monkeypatch.setenv("INDEX_SIGNING_KEY", signing)
    monkeypatch.setenv("JWT_SECRET", jwt_secret)
    monkeypatch.setenv("RESEND_API_KEY", resend_key)
    get_settings.cache_clear()
    try:
        configure_logging(get_settings())
        log = logging.getLogger("documind")
        log.warning("calling gemini with key %s", api_key)
        log.warning("auth secret %s and mail key %s", jwt_secret, resend_key)
        try:
            raise RuntimeError(f"request failed, header x-goog-api-key: {signing}")
        except RuntimeError:
            log.exception("boom")
        out = capsys.readouterr().out
    finally:
        get_settings.cache_clear()
    assert api_key not in out and signing not in out
    assert jwt_secret not in out and resend_key not in out
    assert out.count("[REDACTED]") >= 4
    for line in out.strip().splitlines():
        json.loads(line)  # every line is valid JSON in production
    assert scrub("nothing secret here") == "nothing secret here"


def test_logs_never_contain_questions_or_document_text(make_api, fake_query, fake_llm, new_session, capsys, caplog):
    from app.rag import vector_store

    client = make_api(MIN_RELEVANCE_SCORE="-1")
    sid, h = new_session()
    doc_text = "ZEBRA-DOCUMENT-TEXT-98765 is a unique sentence inside the document. " * 4
    question = "ZEBRA-QUESTION-12345 what does it say?"
    r = client.post("/documents/upload", headers=h, files=[("files", ("a.pdf", make_pdf([doc_text]), PDF_MIME))])
    assert r.status_code == 201
    doc_id = r.json()["documents"][0]["document_id"]
    fake_query.aim_at(vector_store.list_chunks(sid, doc_id)[0].text)

    with caplog.at_level(logging.DEBUG, logger="documind"):
        assert client.post("/chat", headers=h, json={"question": question}).status_code == 200  # happy path
        quiet = TestClient(client.app, raise_server_exceptions=False)  # returns the 500 instead of raising
        fake_llm.reply = RuntimeError("model exploded")  # error paths log too
        assert quiet.post("/chat", headers=h, json={"question": question}).status_code == 500
        fake_llm.reply = "ok"
        fake_query.error = AppError(502, "AI_SERVICE_ERROR", "down")
        assert quiet.post("/chat", headers=h, json={"question": question}).status_code == 502
    everything = caplog.text + capsys.readouterr().out + capsys.readouterr().err
    assert "ZEBRA-QUESTION" not in everything and "ZEBRA-DOCUMENT" not in everything


# ------------------------------------------------------------------------------ .env.example
ENV_EXAMPLE = Path(__file__).resolve().parents[1] / ".env.example"


def _names_in_env_example() -> tuple[set[str], set[str]]:
    """(all names mentioned, names that are active i.e. not commented out)"""
    mentioned, active = set(), set()
    for line in ENV_EXAMPLE.read_text().splitlines():
        m = re.match(r"^(#\s*)?([A-Z][A-Z0-9_]+)=", line)
        if m:
            mentioned.add(m.group(2))
            if not m.group(1):
                active.add(m.group(2))
    return mentioned, active


def test_env_example_lists_every_setting_the_code_reads():
    mentioned, _ = _names_in_env_example()
    missing = {name.upper() for name in Settings.model_fields} - mentioned
    assert not missing, f".env.example is missing: {sorted(missing)}"


def test_env_example_has_no_unknown_variables():
    mentioned, _ = _names_in_env_example()
    unknown = mentioned - {name.upper() for name in Settings.model_fields}
    assert not unknown, f".env.example lists variables the code never reads: {sorted(unknown)}"


def test_env_example_contains_only_placeholders_for_secrets():
    text = ENV_EXAMPLE.read_text()
    assert re.search(r"^INDEX_SIGNING_KEY=REPLACE_", text, re.M)
    assert re.search(r"^GOOGLE_API_KEY=REPLACE_", text, re.M)
    assert not re.search(r"AIza[0-9A-Za-z_\-]{20,}", text)


def test_env_example_has_no_duplicate_definitions():
    """Batch 4 G2 (Task 9): each variable may be actively defined at most once
    in backend/.env.example (a duplicate would silently shadow the first)."""
    seen: dict[str, int] = {}
    for number, line in enumerate(ENV_EXAMPLE.read_text().splitlines(), 1):
        m = re.match(r"^([A-Z][A-Z0-9_]*)=", line)
        if m:
            seen.setdefault(m.group(1), []).append(number)
    duplicates = {name: lines for name, lines in seen.items() if len(lines) > 1}
    assert not duplicates, f"duplicate .env.example definitions: {duplicates}"


def test_env_example_nonsecret_values_match_settings_defaults():
    """Batch 4 G2 (Task 9): every active non-secret, non-placeholder value in
    backend/.env.example must equal the Settings default it documents, so the
    template cannot drift from the code's actual defaults."""
    secret_names = {
        "INDEX_SIGNING_KEY", "JWT_SECRET", "GOOGLE_API_KEY", "GEMINI_API_KEY",
        "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "SMTP_PASSWORD",
        "RESEND_API_KEY", "DATABASE_URL", "DATABASE_URL_DIRECT",
    }
    defaults = Settings(_env_file=None)
    mismatches = []
    for line in ENV_EXAMPLE.read_text().splitlines():
        m = re.match(r"^([A-Z][A-Z0-9_]*)=(.*)$", line)
        if not m:
            continue
        name, raw = m.group(1), m.group(2).strip()
        if name in secret_names or raw.startswith("REPLACE_") or "USER:PASSWORD" in raw:
            continue
        field = name.lower()
        if field not in Settings.model_fields:
            continue
        default = getattr(defaults, field)
        if isinstance(default, bool):
            parsed = raw.lower() == "true"
        elif isinstance(default, float):
            parsed = float(raw)
        elif isinstance(default, int):
            parsed = int(raw)
        else:
            parsed = raw
        if parsed != default:
            mismatches.append(name)
    assert not mismatches, f".env.example values differ from Settings defaults: {mismatches}"


# --------------------------------------------------------------------------- Batch 4 G2: sentinel safety
def test_production_problems_never_echo_credential_sentinels(prod_env):
    """Tasks 6/8: startup problems must be actionable without ever echoing
    credential-shaped input values back into logs/messages."""
    prod_env.setenv("JWT_SECRET", "SENTINEL-SHORT")
    prod_env.setenv("DATABASE_URL", "postgresql://user:SENTINELPASS@[bad/db?sslmode=require")
    prod_env.setenv("EMAIL_PROVIDER", "smtp")
    prod_env.setenv("SMTP_PASSWORD", "SENTINEL-SMTP-PASS")
    problems = find_production_problems(fresh_settings())
    joined = "\n".join(problems)
    assert problems, "sentinel-laden config must still fail closed"
    for sentinel in ("SENTINEL-SHORT", "SENTINELPASS", "SENTINEL-SMTP-PASS"):
        assert sentinel not in joined


def test_production_rejects_credentialed_and_echoes_no_origin(prod_env):
    """Tasks 6/8: an origin carrying userinfo is rejected (it can never be a
    legitimate CORS origin), and malformed-origin problems never echo the
    submitted value."""
    prod_env.setenv(
        "ALLOWED_ORIGINS", f"https://user:SENTINELPASS@example.com,{GOOD_ORIGIN}"
    )
    problems = find_production_problems(fresh_settings())
    assert any("credentials" in p for p in problems), problems
    assert "SENTINELPASS" not in "\n".join(problems)

    prod_env.setenv(
        "ALLOWED_ORIGINS", f"https://SENTINELVALUE.example/path,{GOOD_ORIGIN}"
    )
    problems = find_production_problems(fresh_settings())
    assert any("plain origin" in p for p in problems), problems
    assert "SENTINELVALUE" not in "\n".join(problems)
