"""Settings read from environment variables (and backend/.env if it exists)."""
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parents[1]

# Extra room on top of "max files x max size" for multipart boundaries and form fields.
_BODY_OVERHEAD_BYTES = 1024 * 1024

# The connection string copied straight from .env.example is NOT a real destination. Catch it
# before the first request tries to open a socket to a host literally named "HOST".
_DB_PLACEHOLDER_MARKERS = ("USER:PASSWORD@", "@HOST:", "/DATABASE")


def is_placeholder_database_url(value: str) -> bool:
    stripped = value.strip()
    return (
        not stripped
        or stripped.startswith("REPLACE_")
        or any(marker in stripped for marker in _DB_PLACEHOLDER_MARKERS)
    )


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env", extra="ignore", case_sensitive=False
    )

    # --- Phase 1 ---
    app_version: str = "1.0.0"
    allowed_origins: str = Field(
        default="http://localhost:5173",
        validation_alias=AliasChoices("ALLOWED_ORIGINS", "FRONTEND_ORIGIN"),
    )
    index_signing_key: str = ""
    storage_dir: str = ""  # empty -> backend/app/storage

    # --- Phase 4: production ---
    # "development" (default) is relaxed and friendly for local work.
    # "production" turns on the startup checks, hides /docs, and writes JSON logs.
    # A typo such as "prod" is rejected on purpose: it must never silently run as development.
    app_env: Literal["development", "production"] = Field(
        default="development", validation_alias=AliasChoices("APP_ENV", "ENV")
    )
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    # Chat and uploads both cost Gemini quota. The first limit is per session; the second is
    # ONE shared ceiling for everybody together (a session ID is self-made, so a per-session
    # limit alone can be dodged by inventing new IDs). In memory, single process only.
    chat_rate_limit_per_minute: int = 10
    global_ai_rate_limit_per_minute: int = 60

    # --- Phase 2: Gemini embeddings (the key stays in the backend, never in the frontend) ---
    google_api_key: str = Field(
        default="", validation_alias=AliasChoices("GOOGLE_API_KEY", "GEMINI_API_KEY")
    )
    gemini_embedding_model: str = "gemini-embedding-001"
    # 768 keeps memory small on a free server. The model supports 768 / 1536 / 3072.
    # Changing this later makes old indexes unusable (the dimension check will tell you).
    embedding_dimensions: int = 768
    embedding_batch_size: int = 100  # Gemini accepts at most 100 texts per request
    embedding_max_retries: int = 5  # retries after the first attempt (429 / 5xx only)

    # --- Phase 2: chunking ---
    chunk_size: int = 1000
    chunk_overlap: int = 200

    # --- Phase 2: upload limits ---
    # Local development defaults. The free production stack (Vercel -> Render) uses the
    # supported envelope: MAX_FILE_SIZE_MB=10 and MAX_FILES_PER_UPLOAD=1 (see render.yaml).
    # Larger values may be rejected by the proxy with 413 before the request reaches us and
    # must be verified on the deployed path before being raised.
    max_file_size_mb: float = 10
    max_files_per_upload: int = 5
    max_documents_per_session: int = 20
    upload_rate_limit_per_minute: int = 10

    # --- Phase 2: safety limits against abusive files ---
    max_pdf_pages: int = 300
    max_extracted_chars: int = 2_000_000
    docx_max_zip_entries: int = 1000
    docx_max_uncompressed_mb: int = 100
    docx_max_compression_ratio: int = 100

    # --- Phase 3: chat (RAG) ---
    # Text model used to write answers. Embeddings keep using GEMINI_EMBEDDING_MODEL above.
    gemini_text_model: str = "gemini-3.8-flash"
    # How many chunks are retrieved and shown to Gemini for each question.
    top_k: int = 5
    # Chunks whose cosine similarity (-1..1, higher is closer) is below this are dropped.
    # Valid because the index is IndexFlatIP over unit-length vectors (see vector_store.py).
    min_relevance_score: float = 0.2
    # Longest question accepted, in characters, counted after trimming spaces.
    max_question_length: int = 1000
    # Seconds to wait for Gemini to write an answer / to embed the question.
    generation_timeout_seconds: float = 40
    query_embedding_timeout_seconds: float = 15
    # Extra tries for the question embedding after a 429/5xx (kept low: a person is waiting).
    query_embedding_max_retries: int = 1
    # Upper bound for the answer length (Gemini "thinking" tokens may count towards it).
    max_output_tokens: int = 2048

    # A document stuck in uploaded/processing longer than this is shown as failed
    # (the server was probably restarted while it was working).
    processing_timeout_minutes: int = 15
    # Bound concurrent background document-processing jobs per process to protect RAM.
    max_concurrent_processing_jobs: int = 2
    # Readiness probes are public and Render polls them. Cache the database/schema result
    # briefly so repeated probes cannot amplify load. 0 disables the cache.
    ready_cache_seconds: float = 5.0

    # Longest a DELETE waits for an in-flight chat, upload, or artifact read before the
    # API returns 409 DOCUMENT_BUSY. Keep this below the 120 s Gunicorn worker timeout.
    delete_barrier_timeout_seconds: float = 75.0
    # Longest a post-delete DB confirmation waits for a row lock before the scope is
    # marked BROKEN. Must stay below DELETE_BARRIER_TIMEOUT_SECONDS.
    delete_db_confirm_timeout_seconds: float = 10.0
    # Bound on shutdown draining of tracked executor-thread workers and background jobs.
    # Keep below the 120 s Gunicorn worker timeout.
    worker_shutdown_timeout_seconds: float = 30.0

    # --- Day 2: accounts, database and sessions ---
    # PostgreSQL/Neon connection string. Required in production; when it is empty in
    # development the API uses a PROCESS-LOCAL repository that disappears on restart.
    database_url: str = ""
    # Explicit connection deadline passed to libpq for every new connection.
    database_connect_timeout_seconds: int = 10
    # Bounded pool acquisition: retries apply ONLY to idempotent pool initialisation.
    database_pool_timeout_seconds: float = 10.0
    database_connect_max_attempts: int = 3
    # Each repository (auth and documents) owns one pool. Defaults stay small for the
    # free deployment; raise them only against a verified Neon connection limit.
    database_pool_min_size: int = 1
    database_pool_max_size: int = 5
    # Migration statements run inside a transaction with a local statement_timeout.
    database_migration_statement_timeout_seconds: float = 300.0
    # Advisory-lock acquisition uses a bounded try-lock loop, never an unbounded wait.
    database_advisory_lock_timeout_seconds: float = 60.0
    # DIRECT (non-pooled) Neon URL. Required in production: migrations use only this URL
    # and never fall back to the pooled DATABASE_URL. Local development may omit it and
    # use a localhost DATABASE_URL instead.
    database_url_direct: str = ""
    # Secret for signing short-lived access tokens (HS256). Never sent to the browser.
    jwt_secret: str = ""
    access_token_ttl_minutes: int = 15
    refresh_token_ttl_days: int = 30
    # Hard cap measured from session creation; sliding refresh cannot exceed it.
    session_absolute_ttl_days: int = 90
    # A refresh token rotated within this window gets a distinct error instead of
    # triggering mass revocation. The session is NOT restored.
    refresh_rotation_grace_seconds: float = 10.0
    # Browser path for the refresh cookie. The default matches the API served at /auth.
    # Behind a same-origin proxy that prefixes /api (the Vercel rewrite), set this to
    # /api/auth so the browser actually sends the cookie back on refresh and logout.
    refresh_cookie_path: str = "/auth"
    email_token_ttl_hours: int = 24
    password_reset_ttl_minutes: int = 30
    # Auth endpoints are expensive (argon2 + email), so they get their own in-memory limits.
    # `auth_ip_rate_limit_per_minute` is really a per-client limit: a valid X-Session-ID is
    # used as the bucket, and the direct peer IP is only a fallback. Forwarded headers are
    # never read here (see app/auth/deps.py and DEPLOYMENT.md).
    auth_ip_rate_limit_per_minute: int = 30
    # Secondary per-peer-IP ceiling so rotating X-Session-ID from one IP cannot bypass
    # throttling or exhaust the shared global auth bucket.
    auth_peer_ip_rate_limit_per_minute: int = 120
    auth_email_rate_limit_per_minute: int = 10
    # One shared ceiling for every auth request. It bounds abuse when a client rotates its
    # session ID. Keep it comfortably above normal refresh/login traffic; 300/min supports
    # roughly 4,500 sessions refreshing every 15 minutes with headroom for login bursts.
    auth_global_rate_limit_per_minute: int = 300
    # Progressive per-account login backoff (Batch 1 Task 12): after this many consecutive
    # failed logins for one normalized email, further attempts are refused with 429 until an
    # exponentially growing cooldown (base * 2^(failures-threshold), capped) has elapsed.
    # The counter is in-memory and per process, like the rate limiters above.
    login_backoff_threshold: int = 3
    login_backoff_base_seconds: float = 1.0
    login_backoff_max_seconds: float = 30.0
    # Breached-password check (Task 13, HIBP k-anonymity range API). None means
    # "on in production, off otherwise" so local tests never contact an external service;
    # set true/false explicitly to override. When on, a failure to reach the service
    # fails closed (503) rather than accepting the password unchecked.
    breached_password_check_enabled: bool | None = None
    breached_password_timeout_seconds: float = 3.0
    # Short-lived signed token handed out after a correct password when the account has
    # TOTP MFA enabled; it only authorizes POST /auth/mfa/verify-login (Task 14).
    mfa_challenge_ttl_minutes: int = 5
    # Per-user ceiling on second-factor attempts (TOTP or recovery code) inside one
    # challenge window, on top of the auth rate limiters and login backoff.
    mfa_attempt_limit_per_minute: int = 10

    # Email delivery. No provider is configured by default: signup still works locally, but
    # the response says plainly that no verification email was sent. Production startup
    # refuses to run until a real provider is configured.
    email_provider: Literal["", "smtp", "resend", "console"] = ""
    # Explicit opt-in for a development-only console provider to print raw links. It is
    # refused in production and never enabled by an .env.example placeholder.
    dev_print_email_tokens: bool = False
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_use_tls: bool = True
    resend_api_key: str = ""
    email_from: str = ""
    # Where the emailed links point. Must be HTTPS in production.
    email_verification_base_url: str = "http://localhost:5173/verify-email"
    password_reset_base_url: str = "http://localhost:5173/reset-password"

    # --- Day 3: object storage. Free-tier production (Render Free) uses temporary local
    # disk: set STORAGE_BACKEND=local and STORAGE_DIR=/tmp/documind. Uploads, chunks and
    # search indexes are lost on restart, redeploy or idle spin-down; accounts and sessions
    # stay in PostgreSQL/Neon. "r2" is optional for a paid persistent object-store setup. ---
    storage_backend: Literal["local", "r2"] = "local"
    r2_account_id: str = ""
    r2_access_key_id: str = ""
    r2_secret_access_key: str = ""
    r2_bucket: str = ""
    r2_endpoint: str = ""  # e.g. https://<account-id>.r2.cloudflarestorage.com
    r2_region: str = "auto"
    r2_request_timeout_seconds: float = 15.0
    # Optional object-store availability probe (GET /ready/storage). Disabled by
    # default: enabling it makes one bounded GET of a fixed non-existent key per
    # cache window. It never writes, lists, or enumerates objects.
    storage_healthcheck_enabled: bool = False
    storage_probe_timeout_seconds: float = 3.0
    storage_probe_cache_seconds: float = 60.0

    @field_validator("app_env", mode="before")
    @classmethod
    def _normalise_app_env(cls, value):
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("log_level", mode="before")
    @classmethod
    def _normalise_log_level(cls, value):
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("refresh_cookie_path")
    @classmethod
    def _validate_refresh_cookie_path(cls, value: str) -> str:
        # A cookie path must be an absolute URL path. A value such as `api/auth` or
        # `http://.../api/auth` would silently make the refresh cookie invisible to the
        # browser on /api/auth/refresh and log every user out again after 15 minutes.
        path = value.strip()
        if not path.startswith("/"):
            raise ValueError("REFRESH_COOKIE_PATH must start with '/'.")
        if path != "/" and path.endswith("/"):
            raise ValueError("REFRESH_COOKIE_PATH must not end with '/'.")
        if any(char.isspace() for char in path) or "//" in path:
            raise ValueError("REFRESH_COOKIE_PATH must not contain whitespace or '//'.")
        if urlsplit(path).query or urlsplit(path).fragment:
            raise ValueError("REFRESH_COOKIE_PATH must not contain a query string or fragment.")
        return path

    @model_validator(mode="after")
    def _check_chunk_settings(self) -> "Settings":
        if self.chunk_size < 100:
            raise ValueError("CHUNK_SIZE must be at least 100.")
        if not 0 <= self.chunk_overlap < self.chunk_size:
            raise ValueError("CHUNK_OVERLAP must be >= 0 and smaller than CHUNK_SIZE.")
        if not 1 <= self.embedding_batch_size <= 100:
            raise ValueError("EMBEDDING_BATCH_SIZE must be between 1 and 100.")
        if not 1 <= self.top_k <= 20:
            raise ValueError("TOP_K must be between 1 and 20.")
        if not -1.0 <= self.min_relevance_score <= 1.0:
            raise ValueError("MIN_RELEVANCE_SCORE must be between -1 and 1.")
        if not 1 <= self.max_question_length <= 5000:
            raise ValueError("MAX_QUESTION_LENGTH must be between 1 and 5000.")
        if self.generation_timeout_seconds <= 0 or self.query_embedding_timeout_seconds <= 0:
            raise ValueError("The Gemini timeouts must be greater than 0 seconds.")
        if self.query_embedding_max_retries < 0 or self.max_output_tokens < 64:
            raise ValueError("QUERY_EMBEDDING_MAX_RETRIES must be >= 0 and MAX_OUTPUT_TOKENS >= 64.")
        if self.chat_rate_limit_per_minute < 1 or self.global_ai_rate_limit_per_minute < 1:
            raise ValueError("The rate limits (per minute) must be at least 1.")
        if self.access_token_ttl_minutes < 1 or self.refresh_token_ttl_days < 1:
            raise ValueError("Access-token and refresh-token lifetimes must be at least 1.")
        if self.session_absolute_ttl_days < 1:
            raise ValueError("SESSION_ABSOLUTE_TTL_DAYS must be at least 1.")
        if self.refresh_rotation_grace_seconds < 0:
            raise ValueError("REFRESH_ROTATION_GRACE_SECONDS must be >= 0.")
        if self.email_token_ttl_hours < 1 or self.password_reset_ttl_minutes < 1:
            raise ValueError("Email-token and password-reset lifetimes must be at least 1.")
        if (
            self.auth_ip_rate_limit_per_minute < 1
            or self.auth_peer_ip_rate_limit_per_minute < 1
            or self.auth_email_rate_limit_per_minute < 1
            or self.auth_global_rate_limit_per_minute < 1
        ):
            raise ValueError("The auth rate limits (per minute) must be at least 1.")
        if self.max_concurrent_processing_jobs < 1:
            raise ValueError("MAX_CONCURRENT_PROCESSING_JOBS must be at least 1.")
        if self.login_backoff_threshold < 1:
            raise ValueError("LOGIN_BACKOFF_THRESHOLD must be at least 1.")
        if self.login_backoff_base_seconds <= 0 or self.login_backoff_max_seconds <= 0:
            raise ValueError("The login backoff durations must be greater than 0 seconds.")
        if self.login_backoff_max_seconds < self.login_backoff_base_seconds:
            raise ValueError(
                "LOGIN_BACKOFF_MAX_SECONDS must be greater than or equal to LOGIN_BACKOFF_BASE_SECONDS."
            )
        if self.breached_password_timeout_seconds <= 0:
            raise ValueError("BREACHED_PASSWORD_TIMEOUT_SECONDS must be greater than 0 seconds.")
        if self.mfa_challenge_ttl_minutes < 1:
            raise ValueError("MFA_CHALLENGE_TTL_MINUTES must be at least 1.")
        if self.mfa_attempt_limit_per_minute < 1:
            raise ValueError("MFA_ATTEMPT_LIMIT_PER_MINUTE must be at least 1.")
        if not 1 <= self.smtp_port <= 65535:
            raise ValueError("SMTP_PORT must be a valid TCP port.")
        if self.r2_request_timeout_seconds <= 0:
            raise ValueError("R2_REQUEST_TIMEOUT_SECONDS must be greater than 0.")
        if self.delete_barrier_timeout_seconds <= 0:
            raise ValueError("DELETE_BARRIER_TIMEOUT_SECONDS must be greater than 0.")
        if self.delete_db_confirm_timeout_seconds <= 0:
            raise ValueError("DELETE_DB_CONFIRM_TIMEOUT_SECONDS must be greater than 0.")
        if self.worker_shutdown_timeout_seconds <= 0:
            raise ValueError("WORKER_SHUTDOWN_TIMEOUT_SECONDS must be greater than 0.")
        if self.ready_cache_seconds < 0:
            raise ValueError("READY_CACHE_SECONDS must be >= 0.")
        if not 0 < self.storage_probe_timeout_seconds <= 15:
            raise ValueError("STORAGE_PROBE_TIMEOUT_SECONDS must be in (0, 15].")
        if self.storage_probe_cache_seconds < 0:
            raise ValueError("STORAGE_PROBE_CACHE_SECONDS must be >= 0.")
        if self.storage_healthcheck_enabled and self.storage_probe_cache_seconds < 10:
            raise ValueError(
                "STORAGE_PROBE_CACHE_SECONDS must be at least 10 when the storage "
                "healthcheck is enabled (probe amplification guard)."
            )
        if self.database_pool_timeout_seconds <= 0:
            raise ValueError("DATABASE_POOL_TIMEOUT_SECONDS must be greater than 0.")
        if self.database_connect_max_attempts < 1:
            raise ValueError("DATABASE_CONNECT_MAX_ATTEMPTS must be at least 1.")
        if not 1 <= self.database_connect_timeout_seconds <= 300:
            raise ValueError("DATABASE_CONNECT_TIMEOUT_SECONDS must be between 1 and 300.")
        if self.database_pool_min_size < 1:
            raise ValueError("DATABASE_POOL_MIN_SIZE must be at least 1.")
        if self.database_pool_max_size < self.database_pool_min_size:
            raise ValueError(
                "DATABASE_POOL_MAX_SIZE must be greater than or equal to DATABASE_POOL_MIN_SIZE."
            )
        if self.database_pool_max_size > 100:
            raise ValueError("DATABASE_POOL_MAX_SIZE must be at most 100.")
        if self.database_migration_statement_timeout_seconds <= 0:
            raise ValueError("DATABASE_MIGRATION_STATEMENT_TIMEOUT_SECONDS must be greater than 0.")
        if self.database_advisory_lock_timeout_seconds <= 0:
            raise ValueError("DATABASE_ADVISORY_LOCK_TIMEOUT_SECONDS must be greater than 0.")
        if self.is_production and (
            self.email_provider == "console" or self.dev_print_email_tokens
        ):
            raise ValueError(
                "The development console email provider and raw-token printing are forbidden in production."
            )
        return self

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    @property
    def origins_list(self) -> list[str]:
        items = [o.strip().rstrip("/") for o in self.allowed_origins.split(",")]
        return [o for o in items if o]

    @property
    def storage_path(self) -> Path:
        return Path(self.storage_dir) if self.storage_dir else BACKEND_DIR / "app" / "storage"

    @property
    def refresh_cookie_secure(self) -> bool:
        # Production is HTTPS. Development stays HTTP so a local browser can store the cookie.
        return self.is_production

    @property
    def max_file_size_bytes(self) -> int:
        return int(self.max_file_size_mb * 1024 * 1024)

    @property
    def max_chat_body_bytes(self) -> int:
        # A JSON string can spend up to 12 bytes per character (escaped surrogate pairs),
        # so this is a generous ceiling that still stops multi-megabyte "questions" early.
        return self.max_question_length * 12 + 1024

    @property
    def max_request_body_bytes(self) -> int:
        return self.max_files_per_upload * self.max_file_size_bytes + _BODY_OVERHEAD_BYTES


@lru_cache
def get_settings() -> Settings:
    return Settings()
