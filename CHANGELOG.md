# Changelog

## Deletion, worker lifecycle and auth hardening (Batches 1–5)

Local hardening batches on `part1-frontend-auth`, built on the Task 1 deletion barrier and the
Group A durable artifact snapshot. Migrations `003_mfa.sql` and `004_mfa_recovery_codes.sql`
are part of this working tree (sequence 001–004) and must be applied to a live database only
in order through the separate approved migration procedure; no live migration is implied.

### Batch 1: DB cancellation safety, confirmation protocol and artifact preflight
- The database DELETE now runs in a shielded task. Request cancellation cannot cancel it, and
  an ambiguous outcome is resolved with a bounded `SELECT ... FOR UPDATE` confirmation
  (`DELETE_DB_CONFIRM_TIMEOUT_SECONDS`, `lock_timeout`/`statement_timeout`).
- Artifacts are never restored after the first DB deletion attempt, because the DELETE may
  already have committed. An unresolvable outcome marks the scope BROKEN (`503
  SCOPE_INCONSISTENT`) before the deletion barrier is released.
- `DocumentRepository.confirm_row()` added to the in-memory and PostgreSQL repositories. The
  owner predicate uses `user_id IS NULL` for a NULL owner, never `= NULL`.
- Non-mutating `validate_deletion_target()` preflight checks the authoritative signed
  registry, document entry, `file_type`, expected object key and the chunks/index pair before
  the local cache is reconciled. A missing upload is treated as repairable.

### Batch 2: Registry and vector post-deletion verification
- Strict `inspect_registry_document()` distinguishes a missing registry file (fail closed)
  from a missing document entry, and verifies the signed registry. `verify_document_absent()`
  rejects a still-present entry without changing `_load_registry()` behavior.
- `assert_document_absent()` verifies no metadata chunk references the deleted document,
  `index.ntotal == len(meta.chunks)`, and (when known) that removed vector IDs left the FAISS
  ID map.
- Deletion runs both checks before the DB attempt (compensation still possible) and after the
  DB outcome (never restored). A failure marks the scope BROKEN and returns 503 instead of
  reporting success.

### Batch 3: Worker lifecycle tracking, C2 cancellation safety and shutdown drain
- `WorkerRegistry`/`WorkerHandle` track executor-thread workers and background jobs per event
  loop with session/document metadata. The real `concurrent.futures` completion signal is
  retained, and a record is removed only after the thread has genuinely finished. All
  previously untracked `asyncio.to_thread` call sites are tracked.
- Cancelling the awaiting coroutine no longer lets compensation race a still-running artifact
  worker. The deletion waits for real completion (repeated-cancellation safe, using
  `Task.uncancel()`) before compensating or releasing its barrier. A running thread is never
  claimed stopped.
- Bounded shutdown draining (`WORKER_SHUTDOWN_TIMEOUT_SECONDS`): stop accepting new tracked
  work, wait for active workers, and on timeout keep the records, stay non-accepting, log the
  active workers and report the failure instead of marking unfinished work complete.
- Documents skipped at shutdown keep their status; the existing stale-processing expiry
  marks them failed after a restart.

### Batch 4: BROKEN-scope hardening, deletion regression matrix and documentation
- A thread that already holds an activity lease can no longer acquire another lease once the
  scope is BROKEN, while it can always release the existing one. A BROKEN scope never
  silently returns to normal operation in the same process.
- Upload rollback under BROKEN skips registry/R2 mutation but still removes the local
  temporary upload files, without masking the original exception.
- Added deletion fault-injection coverage for cancel-then-worker-error, cancel-then-
  compensation-failure, repeated DB cancellation, post-DB verification failure on the
  `delete returned None` path, shutdown draining with a blocked deletion worker, and a
  recorder proving no restore happens after the first DB attempt.
- Documented deletion ordering, compensation, worker draining, BROKEN behavior and the
  single-worker assumption in `DEPLOYMENT.md`, with README limitations updated.

### Batch 5: Authentication hardening
- An unverified user's refresh attempt no longer rotates or revokes the presented token.
  `RotationResult` gained an `unverified` status handled by both repositories, and repeated
  attempts stay `403 EMAIL_NOT_VERIFIED` instead of triggering false reuse detection and
  revoking unrelated sessions.
- Added JWT regressions for wrong algorithm, wrong `typ`, wrong issuer/audience,
  non-canonical `sub`/`sid`, and a validly signed token whose session belongs to another user.
- Added authorization regressions for authenticated cross-user document list/get/status/
  delete/chat, access-token rejection after logout, and the `/auth/me` vanished-user case
  (now `401 SESSION_EXPIRED` instead of a 500).

### Batch 5 (Groups 3C–3E): MFA recovery, storage probe, retention reports, audit and deployment configuration
- **MFA recovery codes** (`004_mfa_recovery_codes.sql`): enrolment confirmation generates
  10 single-use recovery codes (shown once; only HMAC hashes stored). Recovery login
  (`POST /auth/mfa/recovery-login`) after a correct password consumes one code, deletes the
  remaining codes, disables MFA, revokes other sessions and requires re-enrolment;
  regeneration requires password plus a current TOTP code.
- **Storage probe disabled by default**: `GET /ready/storage` only probes when
  `STORAGE_HEALTHCHECK_ENABLED=true` (default `false`); when enabled it makes one bounded,
  cached GET of a fixed non-existent key and never writes, lists, or enumerates objects.
- **Report-only retention and orphan tools**: `backend/scripts/purge_expired_auth.py` and
  `backend/scripts/reconcile_orphans.py` only report counts/candidates from operator-supplied
  exports; they connect nowhere and delete nothing. Their 30-day windows are owner-selected proposed values
  (selected proposal; report-only — no purge authorized).
- **Structured security-audit additions**: `SECURITY_AUDIT` log lines cover login, MFA
  (including recovery login/regeneration), password, session-revocation, account-deletion
  and document-purge events with ids/outcome codes only — never emails, passwords, tokens
  or document content.
- **Filebase S3-compatible configuration**: production object storage is Filebase via the
  `r2` backend (`STORAGE_BACKEND=r2`, `R2_ENDPOINT=https://s3.filebase.io`, `R2_REGION=auto`
  in `render.yaml`; Cloudflare R2 remains an alternative), private bucket, rendered disk as
  cache only. Live Filebase path-style/SigV4/bucket-privacy behaviour is **not verified**.
- **Vercel configuration replacement**: `frontend/vercel.mjs` is deleted and replaced by
  `frontend/vercel.ts` (the single supported programmatic entry point) plus
  `frontend/vercel.config.mjs` (logic module: `/api/*` rewrite from `RENDER_BACKEND_URL`,
  headers, pinned commands). The Deployment-readiness entry below describing `vercel.mjs`
  is superseded by this replacement. No live Render/Vercel, Neon, Filebase, Gemini or
  Resend verification is implied by these entries.

## Deployment-readiness pass (Render + Vercel)
No application behaviour changed; this pass closes deployment gaps that would have produced a
broken first deploy. Additive and fail-safe only.
- **One Vercel config, generated from the environment** (`frontend/vercel.mjs`, removed
  `frontend/vercel.json`): the `/api/*` rewrite now reads `RENDER_BACKEND_URL` at build time instead
  of a hand-edited placeholder. Vercel allows only one config file, so the static file is deleted.
  A Vercel build fails with a clear message if the URL is missing, not HTTPS, contains credentials,
  or is still a placeholder. The SPA fallback stays after the `/api` rewrite.
- **Build-time `VITE_API_BASE_URL` guard** (`frontend/build-env.mjs`, `frontend/vite.config.js`):
  a Vercel build fails unless the value normalizes to exactly `/api`, because an empty or full-URL
  value would silently break every API call and the same-origin refresh cookie. Local builds still
  work without it.
- **Backend config validation** (`backend/app/config.py`): `REFRESH_COOKIE_PATH` must be an absolute
  URL path (no `//`, whitespace, query or fragment). `backend/app/startup_checks.py` now warns about
  `REFRESH_COOKIE_PATH=/auth` behind the `/api` proxy, an empty `STORAGE_DIR`, and a missing
  `DATABASE_URL_DIRECT`.
- **Hermetic tests** (`backend/tests/conftest.py`, `test_http_integration.py`): the suite no longer
  inherits a developer's real `backend/.env` database or email provider, so a local run cannot touch
  Neon or send mail.
- **Preflight rewrite** (`scripts/preflight.py`): checks `/ready` (not `/health`), the single dynamic
  Vercel config, `RENDER_BACKEND_URL`, git-tracked junk folders, and the backend server/DB drivers;
  it never reads a real `.env` during the secret scan.
- **Docs** (`DEPLOYMENT.md`, `README.md`, `frontend/.env.example`): Render creation, every env var
  and its source, secret/public classification, Neon pooled/direct mapping, Resend domain rules,
  migration behaviour, the Vercel backend URL, the live checklist, and the Render Free storage
  limitation.
- Tests: 27 new backend tests (`test_deployment_readiness.py`) and 12 new frontend Node tests
  (`build-env`, `vercel-config`). Backend **429 passed, 5 skipped**; frontend **81 passed**; local
  production build **PASS**; preflight **48 passed, 0 failed**.

## Phase 5: Deployment verification pass
No features were added; no existing endpoint or behaviour changed. Only genuine gaps were fixed.
- **Frontend cold-start handling** (`services/wake.js`, `services/api.js`, `components/WakingBanner.jsx`, `pages/ChatPage.jsx`): before the first request (and after 10 quiet minutes) the app pings `/health` until the server answers, retrying every 3 s for up to ~100 s, with a "server is waking up" banner; real answers from the server (for example a configuration error) are shown immediately. Uploads and questions are never retried automatically (that could run them twice). "Check again" now retries too. 8 Node tests (`npm test`, no new packages).
- **`.python-version`** (`3.11.11`, repo root) next to `PYTHON_VERSION` in `render.yaml`.
- **`scripts/preflight.py`**: standard-library safety check (secrets, `.env`, junk folders, localhost, CORS, `render.yaml`, Python version).
- **Docs:** `DEPLOYMENT.md` (8-step overview, honest verification status, chosen Option A, cold start section, troubleshooting rows), README (accurate architecture: vector-only, no hybrid search, no LangChain), `.env.example` comments for `GOOGLE_API_KEY` and `VITE_API_BASE_URL`.
- Variable names unchanged: `GOOGLE_API_KEY`, `VITE_API_BASE_URL`.
- No new Python or npm dependencies. Backend code unchanged.

## Phase 4: Deployment and production readiness
No features were added; Phase 1-3 behaviour and endpoints are unchanged (additive changes only).
- **Fixed two corrupted files in the Phase 3 ZIP** (restored from the Phase 1/2 ZIPs): `backend/app/errors.py` had been overwritten with a copy of `processing/errors.py` (so `AppError`, `error_body` and `register_error_handlers` were missing and the app and all tests failed to import), and the root `.gitignore` contained only `*` (git would ignore every file, and Tailwind skipped all source files, producing a build with no utility classes).
- **Production mode** (`APP_ENV`, `app/config.py`, `app/startup_checks.py`): in production the server refuses to start with a missing/placeholder `INDEX_SIGNING_KEY` or `GOOGLE_API_KEY`, an unset `ALLOWED_ORIGINS`, a `*` or non-`https` origin, or an unwritable storage folder, and lists every problem at once. `/docs`, `/redoc`, `/openapi.json` are off in production. A bad `APP_ENV` value is rejected.
- **Logging** (`app/logging_config.py`, `LOG_LEVEL`): readable lines in development, JSON lines in production; secrets are scrubbed from every line and traceback.
- **Rate limits**: `/chat` per session (`CHAT_RATE_LIMIT_PER_MINUTE`) and one shared ceiling for chat + uploads (`GLOBAL_AI_RATE_LIMIT_PER_MINUTE`); the limiter now forgets idle keys (it used to grow with every session ID) and accepts a custom message (default text unchanged).
- **Frontend**: no `localhost` fallback in production builds (clear message instead), friendlier network-error text, `RATE_LIMITED` is retryable, small mobile layout fixes (document row wraps, textarea can shrink). Not browser-tested.
- **Deployment files**: `render.yaml` (full `PYTHON_VERSION` `3.11.11`, `APP_ENV`, `--workers 1`, commented persistent-disk option), exact pins for the Phase 2 packages in `requirements.txt` (the versions that passed the tests on Python 3.11.18), `.env.example` now lists every setting (incl. `STORAGE_DIR`, `APP_VERSION`), `.gitignore` restored and extended, `DEPLOYMENT.md`.
- Tests: 56 new (289 total), including a test that `.env.example` lists every setting the code reads.
- No new Python or npm dependencies.

## Phase 3: RAG chat
- **`POST /chat`** (`app/api/chat.py`, `app/services/chat.py`): validates the session (existing UUID v4 check) and the question (`INVALID_QUESTION`: missing, not text, blank, longer than `MAX_QUESTION_LENGTH`), embeds the question, searches the session's verified FAISS index, asks Gemini, returns `{answer, sources[]}`.
- **Retrieval** (`rag/embeddings.py`, `rag/vector_store.py`): `embed_query` uses the same model and dimension as indexing with task type `RETRIEVAL_QUERY` (the counterpart of `RETRIEVAL_DOCUMENT`), fewer retries and a timeout. `vector_store.search` and `load_for_search` read through the existing signed `load_store` (no bypass). Configurable `TOP_K`; cosine-similarity threshold `MIN_RELEVANCE_SCORE` (valid for `IndexFlatIP` over unit vectors). Only chunks of `ready` documents are returned; the document list and the index are read under one session lock.
- **Generation** (`rag/generation.py`): system instruction (answer only from context, never invent, exact fallback sentence), excerpts and question wrapped in markers with a per-request random token (prompt-injection defence), timeout, one retry for 429/5xx, handling of blocked / empty / truncated responses, fixed error messages (no SDK text, no key, no stack traces).
- **Error codes**: `NO_DOCUMENTS`, `DOCUMENTS_NOT_READY` (409), `INVALID_QUESTION` (422), `AI_RATE_LIMITED` (429), `AI_TIMEOUT` (504), `AI_SERVICE_ERROR` / `AI_AUTH_FAILED` / `AI_MODEL_NOT_FOUND` / `AI_EMPTY_RESPONSE` (502), `AI_RESPONSE_BLOCKED` (422); existing `INDEX_INTEGRITY_FAILED`, `INVALID_SESSION_ID`, `EMBEDDING_NOT_CONFIGURED` are reused.
- **Phase 2 files touched** (behaviour of existing endpoints unchanged): `embeddings._call_gemini` now delegates to a shared `_embed_request` (same SDK call, same arguments); `BodySizeLimitMiddleware` accepts optional per-path limits (only `/chat` uses one); `main.py` registers the router and the `/chat` body limit; new settings in `config.py` / `.env.example`.
- **Frontend**: `ChatPanel`, `MessageBubble`, `SourceList`, `useChat`, `utils/chatErrors.js`; `sendChatQuestion` added to the existing `services/api.js` (same Axios instance and `X-Session-ID`). Message list, Enter / Shift+Enter, loading indicator, auto-scroll, input disabled while waiting, friendly messages per error code (with "Try again" where useful), empty states, expandable source snippets, `aria-live` log region. History in React state only.
- Tests: 102 new backend tests (233 total), including tests that run the real `google-genai` SDK against a fake Gemini server on localhost.
- No new Python or npm dependencies.

## Phase 2: Document ingestion pipeline
- **Upload API**: `POST /documents/upload` (multipart, up to 5 files, 10 MB each, PDF/DOCX), `GET /documents`, `GET /documents/{id}`, `GET /documents/{id}/status`, `DELETE /documents/{id}`. Status lifecycle `uploaded -> processing -> ready | failed` with an error code and message. Background processing.
- **Validation**: extension + MIME + magic bytes + "really opens"; size enforced while streaming (plus a request-body size middleware); empty/corrupt files rejected; filenames sanitized; files stored under server-generated UUID paths; DOCX zip-bomb guard (entries, unpacked size, ratio).
- **Extraction and cleaning**: PDF per page with page numbers (pypdf); DOCX by paragraph/table row with `paragraph_index` (no real pages, documented); scanned PDFs detected and refused ("OCR not supported"); unicode/whitespace normalization with paragraph breaks kept.
- **Chunking**: 1000 chars / 200 overlap (configurable); paragraph -> sentence -> word boundaries; each chunk has `document_id`, `filename`, `page_number`, `chunk_index` (+ `paragraph_index`, `char_count`).
- **Embeddings**: `gemini-embedding-001`, `RETRIEVAL_DOCUMENT`, batched, exponential-backoff retries on 429/5xx/network errors, response validation, vectors normalized.
- **FAISS**: per-session index (`IndexIDMap2(IndexFlatIP)`), add and delete by document, saved with `faiss.write_index` + JSON metadata, signed and verified with the existing `INDEX_SIGNING_KEY` helpers; consistency checks on load; atomic writes under a per-session lock. No pickle.
- **Security**: per-session upload rate limit (429), per-session document cap, session ownership on every route (404 for other sessions' documents), Gemini key backend-only and never logged.
- **Frontend**: drag-and-drop/file picker, upload progress, success/error messages, documents list with status (polls while processing), delete with confirmation.
- **Phase 1 fixes/changes**: `session.js` now reuses one fallback ID when localStorage is blocked (previously a new ID per request) and replaces an invalid stored ID; `errors.py` maps 413; `integrity.py` docstring and the UI hint now say Phase 2; README commands are for Windows CMD.
- New settings in `.env.example`; new packages in `requirements.txt` (minimum versions, see the note in that file).
- Tests: Phase 2 pytest suite added (the 16 Phase 1 tests are unchanged).

## Phase 1: Setup, skeleton, /health, CORS, React + Tailwind
- Backend: FastAPI app factory, settings from environment, one JSON error shape, CORS from ALLOWED_ORIGINS.
- `GET /health` returns `status`, `version` and (new) `index_integrity`: `configured`, `key_missing` or `key_invalid`. The key itself is never returned.
- `INDEX_SIGNING_KEY` HMAC-SHA256 integrity module (`app/security/integrity.py`): sign/verify helpers. Missing/placeholder/short key -> 503 with a clear message. Bad or missing signature -> refuse to load and ask for re-upload. No unsafe deserialization anywhere (enforced by a test).
- `X-Session-ID` validation dependency (UUID v4 only) for later phases.
- Frontend: Vite + React + Tailwind v4 status page; Axios client adds `X-Session-ID`; session UUID in localStorage.
- 16 backend tests.

Contract note: `/health` gained one extra field (`index_integrity`) compared with the Phase 0 contract. Existing fields are unchanged.
