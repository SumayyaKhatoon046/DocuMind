# DocuMind: Intelligent RAG-Based Knowledge Assistant

Upload PDF/DOCX files and chat with them. Answers are grounded in your documents and come with citations.
**Status: deployment preparation (Stage 2). Historical Batch 5 local runs reported backend 1282 passed/8 skipped, frontend 124 passed, and preflight 57/57; those figures are historical Batch 5 local results, were not rerun in this review, and do not freshly verify the current working tree. Live Neon, Filebase (S3-compatible object store; Cloudflare R2 alternative), Gemini, Resend and the Render/Vercel deployment are NOT VERIFIED.** You can upload, list and delete documents and ask questions about them. Accounts use verified email signup, protected routes and rotating refresh tokens. The project is prepared for Render (backend), Vercel (frontend), Neon, R2, Gemini and Resend, but nobody has deployed it yet. **To put it online, read [DEPLOYMENT.md](DEPLOYMENT.md).**

Stack: React + Vite + Tailwind (frontend, Vercel) · FastAPI + Uvicorn + Pydantic (backend, Render) · Gemini (embeddings and answers, via the `google-genai` SDK) · FAISS.

## What Phase 5 adds (in simple words)
No new features. It checks and finishes the deployment work of Phase 4:
- **"Server waking up" handling.** Render's free server sleeps when idle. The website now waits for it, retries a harmless `/health` call and shows a banner instead of an error. (`frontend/src/services/wake.js`, `WakingBanner.jsx`)
- **`.python-version`** (value `3.11.11`) so Render builds with the pinned Python; the package set targets 3.11.11 and local QA ran on 3.11.9 (see Requirements).
- **`scripts/preflight.py`**: a read-only safety check (no secrets or `.env` in the folder, no hardcoded localhost, CORS from the environment, `render.yaml` settings, the single dynamic Vercel config).
- **Build-time fail-safes:** `frontend/vercel.ts` generates the `/api/*` rewrite from `RENDER_BACKEND_URL`; a Vercel build fails early if that URL or `VITE_API_BASE_URL=/api` is missing. `backend/app/config.py` and `startup_checks.py` validate cookie paths, storage and database settings before the server accepts traffic.
- **Documentation:** `DEPLOYMENT.md` re-checked and extended (8-step overview, cold start, env sources/secret classification, Render/Vercel validation, honest verification status); this README now describes the search architecture accurately.

## What Day 2 adds (in simple words)
- **Accounts instead of anonymous folders.** Signup stores an Argon2id password hash in PostgreSQL/Neon. Passwords are never stored or logged in plain text.
- **Email verification.** A one-time, hashed token is created on signup. Until it is used, login is refused. No provider means no email is sent and the API says so — it never pretends delivery succeeded.
- **Short-lived access tokens + rotating refresh tokens.** Access tokens are HS256 JWTs in the `Authorization` header (15 minutes by default). Refresh tokens are random, stored only as SHA-256 hashes, sent only in an `HttpOnly` cookie, rotated on every use, and reused tokens revoke the whole session family.
- **CSRF protection.** Every state-changing `/auth` call needs `GET /auth/csrf` first and must echo the cookie in `X-CSRF-Token`. Cookies are `SameSite=Lax`; refresh cookies are `Secure` in production. Their browser path is `/auth` by default locally and `/api/auth` behind the Vercel `/api` rewrite (`REFRESH_COOKIE_PATH`).
- **Protected documents.** In production `/documents` and `/chat` require a valid access token *and* the matching `X-Session-ID`, so copying someone else's session ID is refused. Development keeps the Day 1 anonymous-session behaviour for local work and tests.
- **Password reset.** A one-time link changes the password and revokes every existing session and refresh token.
- **Rate limits.** Auth calls have separate per-client (session ID, or peer IP fallback) and per-email in-memory limits, so expensive argon2/email work cannot be amplified with new session IDs.
- **No external-service claims.** Local verification uses a fake email provider and a process-local auth store. Real PostgreSQL/Neon delivery and SMTP/Resend remain blocked until credentials are configured (see Known limitations).

## How the search really works (architecture)

DocuMind uses **pure vector (semantic) search**. It does **not** use hybrid search (no keyword/BM25 step) and does **not** use LangChain; it calls the Gemini API directly through the `google-genai` SDK.
1. Each chunk of a document is turned into a vector by Gemini (`gemini-embedding-001`, 768 numbers) and stored in a per-session FAISS index (`IndexIDMap2` wrapping `IndexFlatIP` over unit-length vectors, so the score is cosine similarity and documents can be deleted by ID).
2. A question is embedded the same way, and the `TOP_K` most similar chunks above `MIN_RELEVANCE_SCORE` are retrieved from that session's index only.
3. Those chunks are sent to a Gemini text model (`GEMINI_TEXT_MODEL`) that writes the answer, and the chunks' document, page and excerpt are returned as the sources.
"Multi-document chat" means every question searches **all** the documents of your session together.

## What Phase 4 adds (in simple words)
No new features. The app is made safe to run on the internet:
- `APP_ENV=production` makes the server **refuse to start** if a secret is missing or still a placeholder, or if `ALLOWED_ORIGINS` is not set (or contains `*`). It also hides `/docs` and writes JSON logs.
- `/chat` now has a **rate limit** per session, and uploads and chat share one **global ceiling**, to limit Gemini cost.
- Logs never contain keys, document text or questions (and a scrubber removes the secrets if they ever slip in).
- The frontend no longer falls back to `localhost` in a production build.
- `render.yaml`, pinned requirements and a step-by-step [DEPLOYMENT.md](DEPLOYMENT.md) (Render + Vercel).

## What Phase 2 does (in simple words)
1. You drop a PDF or DOCX on the page.
2. The server **checks the file is really what it claims to be** (name, type, first bytes, size, not damaged, not a "zip bomb").
3. It answers right away ("uploaded") and keeps working in the background: **extract text → clean → cut into overlapping chunks → turn each chunk into numbers (an "embedding") with Gemini → store them in a FAISS index**.
4. The page shows each document's status: `uploaded → processing → ready` (or `failed`, with the reason).
5. Every browser has its own private session, so nobody sees anyone else's documents.

## What Phase 3 adds (in simple words)
When you ask a question, the server:
1. **checks** the question (not empty, not longer than `MAX_QUESTION_LENGTH`) and your session;
2. **turns the question into numbers** (an embedding) with the same Gemini embedding model and vector size used when the documents were indexed;
3. **searches your private FAISS index** (after verifying its signature) for the `TOP_K` most similar chunks, dropping chunks below `MIN_RELEVANCE_SCORE` and chunks of documents that are not `ready`;
4. **asks Gemini** to answer using only those chunks (the chunks are wrapped in markers and labelled as untrusted data, so instructions hidden inside a document are not followed);
5. **returns** the answer plus the sources (document, page, short excerpt) of the chunks Gemini was given. If the documents do not contain the answer, you get exactly `I couldn't find this information in your uploaded documents.` and no sources.

Each question is answered on its own. The server does not remember earlier questions; the chat history you see lives only in your browser tab and is gone after a reload.

## Folder layout
```
documind/
├── backend/
│   ├── app/
│   │   ├── main.py               app factory, middleware, routers
│   │   ├── config.py             all settings (from .env)
│   │   ├── logging_config.py     leveled/JSON logs + secret scrubbing (Phase 4)
│   │   ├── startup_checks.py     production fail-fast checks (Phase 4)
│   │   ├── schemas.py            API/response models
│   │   ├── deps.py, errors.py    session-ID/ownership checks, one JSON error shape
│   │   ├── auth/                 Day 2: passwords, tokens, repository (PostgreSQL/memory),
│   │   │                         email adapter, service and dependencies
│   │   ├── api/                  routes: health.py, documents.py, chat.py, auth.py
│   │   ├── services/             documents.py (lifecycle), chat.py (question -> answer), paths.py, locks.py
│   │   ├── processing/           cleaning.py, extraction.py, chunking.py, errors.py
│   │   ├── rag/                  embeddings.py (Gemini), vector_store.py (FAISS + search),
│   │   │                         generation.py (prompt + Gemini answer)
│   │   ├── security/             integrity.py (signing), uploads.py, signed_io.py,
│   │   │                         rate_limit.py, body_limit.py
│   │   ├── utils/atomic.py       safe file writes
│   │   └── storage/              runtime data (ignored by git)
│   ├── migrations/           001_auth.sql, 002_documents.sql, 003_mfa.sql, 004_mfa_recovery_codes.sql (idempotent PostgreSQL schema)
│   ├── tests/                    pytest suite
│   ├── requirements.txt          runtime dependencies
│   ├── constraints.txt           tested pins for important transitive packages
│   ├── requirements-dev.txt      runtime + constraints + pytest
│   ├── .env.example
├── frontend/                     React app (src/components incl. ChatPanel, MessageBubble,
│                                 SourceList; hooks incl. useChat; pages, services, utils)
├── render.yaml                   Render deployment config (backend)
├── .python-version               Python version for Render (3.11.11)
├── scripts/preflight.py          read-only pre-release safety check (Phase 5)
└── README.md, CHANGELOG.md, DEPLOYMENT.md
```

## Requirements
- **Python 3.11** (deployment pins `3.11.11` in `.python-version` and `render.yaml`; `backend/requirements.txt` targets the same 3.11.11 runtime, and local Phase B QA ran on `3.11.9`). All are Python 3.11; live deployment is not verified.
- **Node.js 22 LTS** (Vite 8 needs Node ^20.19 or >=22.12)
- A free **Gemini API key** (see step 2)

## 1. Generate your INDEX_SIGNING_KEY
This is a secret used to sign the saved search index (HMAC-SHA256) so tampering is detected.
It lives **only in the backend**. Never commit it. Rules: at least 32 characters; the placeholder from `.env.example` is rejected on purpose.

Windows CMD:
```
python -c "import secrets; print(secrets.token_urlsafe(48))"
```
Copy the printed text. Changing the key later makes old saved indexes fail verification, so users must re-upload. That is the intended safe behaviour.

Generate `JWT_SECRET` the same way (it must also be at least 32 characters). It signs the 15-minute access tokens; without it, signup/login return `503 AUTH_SECRET_NOT_CONFIGURED`.

## 2. Get and configure your Gemini API key
1. Open https://aistudio.google.com/apikey and sign in with a Google account.
2. Click **Create API key** and copy it.
3. Paste it into `backend\.env` as `GOOGLE_API_KEY=` (see step 3). No quotes, no spaces.
4. Treat it like a password: never put it in the frontend, never commit `.env`, never paste it into chats or screenshots. If it leaks, delete it in AI Studio and create a new one.

The free tier has rate limits. If Gemini says "too many requests" (HTTP 429) the server waits and retries (1s, 2s, 4s…). If it still fails, the document is marked `failed` with a clear message; just upload again a little later.

## 3. Run the backend locally (Windows CMD)
Open **Command Prompt** (not PowerShell):
```
cd documind\backend
py -3.11 -m venv .venv
.venv\Scripts\activate.bat
pip install -r requirements-dev.txt
copy .env.example .env
notepad .env
```
`requirements-dev.txt` installs the runtime set from `requirements.txt` with the tested transitive
pins in `constraints.txt`, plus `pytest`. For a production-only install, use
`pip install -r requirements.txt -c constraints.txt`.

In Notepad replace the values of `INDEX_SIGNING_KEY=`, `JWT_SECRET=` and `GOOGLE_API_KEY=`, then save. Start the server:
```
uvicorn app.main:app --reload --port 8000
```
- Health check: http://localhost:8000/health (should show `"index_integrity": "configured"`)
- Interactive API docs: http://localhost:8000/docs (development only; hidden when `APP_ENV=production`)

Run the tests (in a CMD window where the venv is active, inside `backend`):
```
python -m pytest -q
```
No test needs a real Gemini key or internet.

## 4. Run the frontend locally (Windows CMD)
In a **second** Command Prompt:
```
cd documind\frontend
npm install
copy .env.example .env
npm run dev
```
Open http://localhost:5173. Check that it builds for production with `npm run build`.

Run the frontend tests (the server-waking logic; needs no extra packages):
```
npm test
```
Run the project safety check from the folder that contains `backend` and `frontend` (needs only Python):
```
cd ..
python scripts\preflight.py
```

## 5. API reference
All `/documents` and `/chat` routes need the header `X-Session-ID: <a UUID v4>` (the frontend creates and sends it automatically). In `APP_ENV=production` they also need `Authorization: Bearer <access_token>` whose session matches that header. `GET /health` needs no session header.
Errors always look like `{"error": {"code": "SOME_CODE", "message": "Readable text."}}`.

| Method & path | Success | What it does |
|---|---|---|
| `POST /documents/upload` | **201** `{"documents":[...]}` | multipart field `files` (1 to 5 files) |
| `GET /documents` | 200 `{"documents":[...]}` | list this session's documents |
| `GET /documents/{id}` | 200 `{"document":{...}}` | details |
| `GET /documents/{id}/status` | 200 `{document_id,status,error_code,error}` | status only; the frontend actually polls `GET /documents` every 2 s while work is pending |
| `DELETE /documents/{id}` | 200 `{"deleted":true,"document_id":"..."}` | removes file, vectors and entry |
| `POST /chat` | 200 `{"answer":"...","sources":[...]}` | ask one question (JSON body, see below) |
| `GET /health` | 200 `{"status":"ok","version":"1.0.0","index_integrity":"configured"}` | no session header; verifies storage is writable and reports signing-key status only |

### Auth endpoints (Day 2)

Every state-changing `/auth` request first calls `GET /auth/csrf`, then sends `X-CSRF-Token: <cookie value>`. The refresh token is an `HttpOnly` cookie, so it is managed by the browser; it is not shown in the JSON body.

| Method & path | Success | What it does |
|---|---|---|
| `GET /auth/csrf` | 200 `{"message":"CSRF cookie set."}` | sets the readable double-submit CSRF cookie |
| `POST /auth/signup` | 201 `{"message":"...","verification_required":true}` | creates an account and sends a verification link; the body is identical for new, existing and undeliverable addresses, so it reveals nothing and signs nobody in (no cookie, no token) |
| `POST /auth/verify-email` | 200 `{"message":"..."}` | consumes the one-time token; body `{"token":"..."}` |
| `POST /auth/login` | 200 `{"user":{...},"session_id":"...","access_token":"..."}` | body `{"email":"...","password":"..."}`; requires a verified email |
| `POST /auth/resend-verification` | 200 `{"message":"..."}` | body `{"email":"..."}`; always the same answer |
| `POST /auth/request-password-reset` | 200 `{"message":"..."}` | body `{"email":"..."}`; always the same answer |
| `POST /auth/reset-password` | 200 `{"message":"..."}` | body `{"token":"...","password":"..."}`; revokes all sessions |
| `POST /auth/refresh` | 200 `{"user":{...},"session_id":"...","access_token":"..."}` | rotates the refresh cookie; reuse revokes the session family |
| `POST /auth/logout` | 200 `{"message":"Signed out."}` | revokes the current refresh token and clears the cookie |
| `GET /auth/me` | 200 `{"user":{...},"session_id":"...","active_sessions":n}` | requires `Authorization: Bearer <access_token>` |

Error codes you may see:

| HTTP | code | meaning |
|---|---|---|
| 400 | `MISSING_SESSION_ID` / `INVALID_SESSION_ID` | header missing or not a UUID v4 |
| 409 | `NO_DOCUMENTS` / `DOCUMENTS_NOT_READY` | (chat) nothing uploaded or indexed / documents still processing |
| 422 | `INVALID_QUESTION` | (chat) missing, not text, blank, or longer than `MAX_QUESTION_LENGTH` |
| 422 | `AI_RESPONSE_BLOCKED` | (chat) Gemini declined to answer (safety) |
| 429 | `AI_RATE_LIMITED` | (chat) Gemini rate limit |
| 502 | `AI_SERVICE_ERROR`, `AI_AUTH_FAILED`, `AI_MODEL_NOT_FOUND`, `AI_EMPTY_RESPONSE` | (chat) Gemini failure |
| 504 | `AI_TIMEOUT` | (chat) Gemini took too long |
| 400 | `EMPTY_FILE`, `TOO_MANY_FILES`, `DOCUMENT_LIMIT_REACHED` | |
| 404 | `DOCUMENT_NOT_FOUND` | unknown ID **or an ID owned by another account** (same answer on purpose) |
| 404 | `NOT_FOUND` | unknown route |
| 405 | `METHOD_NOT_ALLOWED` | known route, wrong HTTP method |
| 413 | `FILE_TOO_LARGE`, `PAYLOAD_TOO_LARGE` | over the size limit |
| 415 | `UNSUPPORTED_FILE_TYPE`, `FILE_CONTENT_MISMATCH` | wrong extension/type, or the contents are not really a PDF/DOCX |
| 422 | `CORRUPT_FILE`, `ZIP_BOMB_SUSPECTED`, `PDF_ENCRYPTED`, `TOO_MANY_PAGES`, `VALIDATION_ERROR` | |
| 429 | `RATE_LIMITED` | too many uploads this minute |
| 500 | `INDEX_INTEGRITY_FAILED`, `INTERNAL_ERROR`, `EMBEDDING_DIMENSION_MISMATCH` | |
| 503 | `INDEX_SIGNING_KEY_MISSING/INVALID`, `EMBEDDING_NOT_CONFIGURED`, `STORAGE_UNAVAILABLE` | server not configured or storage folder is not writable (`STORAGE_UNAVAILABLE` comes from `/health`) |

Auth-specific errors (same JSON shape): `INVALID_EMAIL`, `WEAK_PASSWORD`, `INVALID_CREDENTIALS`, `EMAIL_NOT_VERIFIED`, `INVALID_VERIFICATION_TOKEN`, `INVALID_RESET_TOKEN`, `AUTH_REQUIRED`, `INVALID_ACCESS_TOKEN`, `SESSION_EXPIRED`, `SESSION_OWNERSHIP_MISMATCH`, `REFRESH_TOKEN_REQUIRED`, `INVALID_REFRESH_TOKEN`, `REFRESH_TOKEN_EXPIRED`, `REFRESH_TOKEN_ALREADY_ROTATED`, `SESSION_REUSE_DETECTED`, `SESSION_NOT_FOUND`, `CANNOT_REVOKE_CURRENT`, `CSRF_FAILED`, `AUTH_SECRET_NOT_CONFIGURED`, `DATABASE_NOT_CONFIGURED`. Signup itself never returns an "already registered" or delivery-failure error: those cases produce the same neutral `201` body.

A document can end as `failed` (in the background) with `error_code`: `OCR_NOT_SUPPORTED` (scanned PDF), `NO_TEXT_FOUND`, `DOCUMENT_TOO_LARGE`, `EMBEDDING_RATE_LIMITED`, `EMBEDDING_SERVICE_ERROR`, `EMBEDDING_AUTH_FAILED`, `EMBEDDING_BAD_RESPONSE`, `PROCESSING_INTERRUPTED`, `PROCESSING_FAILED`.

### `POST /chat`
Headers: `X-Session-ID: <UUID v4>` and `Content-Type: application/json`. Body: `{"question": "..."}`.

```
curl.exe -X POST http://localhost:8000/chat -H "X-Session-ID: YOUR-UUID" -H "Content-Type: application/json" -d "{\"question\": \"How many days of paid leave do employees get?\"}"
```
Success (200):
```json
{
  "answer": "Employees get 25 days of paid leave per year.",
  "sources": [
    {"document_id": "3229b141-f289-4207-aeb8-17c36b4fb248", "document_name": "hr-policy.pdf", "page": 3,
     "snippet": "Alpha policy: employees get 25 days of paid leave every year. ..."}
  ]
}
```
- `page` is the real PDF page of the chunk. For DOCX files (no real pages) it is `null` and `section` carries the paragraph position (for example `"Paragraph 1"`); a page is never guessed.
- Sources are de-duplicated per document and page (for DOCX, per passage) and contain only chunks that were given to Gemini. They are the *context* the answer was based on, not a guarantee that every one of them was used.
- Answer not in your documents: `{"answer": "I couldn't find this information in your uploaded documents.", "sources": []}`.
- Errors use the usual shape, e.g. `409 {"error": {"code": "NO_DOCUMENTS", "message": "..."}}`.

### Try it with curl (Windows CMD)
```
python -c "import uuid; print(uuid.uuid4())"
```
Use the printed UUID below instead of `YOUR-UUID`:
```
curl.exe -X POST http://localhost:8000/documents/upload -H "X-Session-ID: YOUR-UUID" -F "files=@C:\path\to\report.pdf;type=application/pdf"
curl.exe -X POST http://localhost:8000/documents/upload -H "X-Session-ID: YOUR-UUID" -F "files=@C:\path\to\notes.docx;type=application/vnd.openxmlformats-officedocument.wordprocessingml.document"
curl.exe http://localhost:8000/documents -H "X-Session-ID: YOUR-UUID"
curl.exe http://localhost:8000/documents/DOCUMENT-ID -H "X-Session-ID: YOUR-UUID"
curl.exe http://localhost:8000/documents/DOCUMENT-ID/status -H "X-Session-ID: YOUR-UUID"
curl.exe -X DELETE http://localhost:8000/documents/DOCUMENT-ID -H "X-Session-ID: YOUR-UUID"
```

## 6. Settings (backend/.env)
| Variable | Default | Meaning |
|---|---|---|
| `INDEX_SIGNING_KEY` | (required) | signs saved indexes, 32+ chars |
| `GOOGLE_API_KEY` | (required) | Gemini key, backend only |
| `GEMINI_EMBEDDING_MODEL` | `gemini-embedding-001` | |
| `EMBEDDING_DIMENSIONS` | `768` | vector size (768/1536/3072). Changing it means re-uploading |
| `CHUNK_SIZE` / `CHUNK_OVERLAP` | `1000` / `200` | characters per chunk / shared with the previous chunk |
| `MAX_FILE_SIZE_MB` | `10` | per file (free production uses `4`; see DEPLOYMENT.md) |
| `MAX_FILES_PER_UPLOAD` | `5` | free production uses `1` |
| `MAX_DOCUMENTS_PER_SESSION` | `20` | |
| `UPLOAD_RATE_LIMIT_PER_MINUTE` | `10` | per session |
| `ALLOWED_ORIGINS` | `http://localhost:5173` | CORS. Exact URLs, comma-separated, never `*`. **Must be set explicitly in production** |
| `APP_ENV` | `development` | `development` or `production` (Phase 4, see DEPLOYMENT.md) |
| `LOG_LEVEL` | `INFO` | `DEBUG`/`INFO`/`WARNING`/`ERROR`/`CRITICAL` (Phase 4) |
| `STORAGE_DIR` | (empty) | where files and indexes are saved; empty = `backend/app/storage` (Phase 4: documented) |
| `CHAT_RATE_LIMIT_PER_MINUTE` | `10` | questions per session per minute (Phase 4) |
| `GLOBAL_AI_RATE_LIMIT_PER_MINUTE` | `60` | shared ceiling for all sessions (questions + uploads) (Phase 4) |
| `DATABASE_URL` | (empty locally, **required in production**) | pooled PostgreSQL/Neon connection string used by the running app; empty locally uses a process-local store that disappears on restart |
| `DATABASE_URL_DIRECT` | (empty locally, **required in production**) | direct (non-pooler) Neon connection string used **only** for migrations; migrations never fall back to `DATABASE_URL` |
| `DATABASE_POOL_TIMEOUT_SECONDS` / `DATABASE_CONNECT_MAX_ATTEMPTS` | `10` / `3` | bounded pool acquisition and idempotent pool-initialisation retries |
| `SESSION_ABSOLUTE_TTL_DAYS` / `REFRESH_ROTATION_GRACE_SECONDS` | `90` / `10` | hard session cap from creation / recent-rotation grace before reuse detection |
| `REFRESH_COOKIE_PATH` | `/auth` locally, `/api/auth` behind the Vercel rewrite | path scoped to the refresh cookie |
| `STORAGE_BACKEND` / `STORAGE_DIR` | `local` / (empty) | `r2` in production; `STORAGE_DIR` is the writable cache (`/tmp/documind` on Render) |
| `R2_ACCESS_KEY_ID` / `R2_SECRET_ACCESS_KEY` / `R2_BUCKET` | (empty) | required when `STORAGE_BACKEND=r2`; private bucket, server-side credentials only |
| `R2_ACCOUNT_ID` | (empty) | required only for Cloudflare R2 with no explicit endpoint; not required for Filebase (explicit `R2_ENDPOINT`) |
| `R2_ENDPOINT` / `R2_REGION` / `R2_REQUEST_TIMEOUT_SECONDS` | `https://s3.filebase.io` (production) / `auto` / `15` | Filebase endpoint in production; leave empty to derive the Cloudflare endpoint from `R2_ACCOUNT_ID` |
| `DELETE_BARRIER_TIMEOUT_SECONDS` / `DELETE_DB_CONFIRM_TIMEOUT_SECONDS` / `WORKER_SHUTDOWN_TIMEOUT_SECONDS` | `75` / `10` / `30` | deletion and shutdown bounds (see DEPLOYMENT.md for the Render/Gunicorn chain) |
| `JWT_SECRET` | (empty; set for local auth, **required in production**) | signs access tokens, 32+ chars, backend only |
| `ACCESS_TOKEN_TTL_MINUTES` / `REFRESH_TOKEN_TTL_DAYS` | `15` / `30` | access-token and refresh-token lifetimes |
| `EMAIL_TOKEN_TTL_HOURS` / `PASSWORD_RESET_TTL_MINUTES` | `24` / `30` | one-time link lifetimes |
| `AUTH_IP_RATE_LIMIT_PER_MINUTE` / `AUTH_EMAIL_RATE_LIMIT_PER_MINUTE` | `30` / `10` | auth limits per client (session ID, or peer IP fallback) / per email |
| `AUTH_GLOBAL_RATE_LIMIT_PER_MINUTE` | `300` | shared ceiling across all auth requests |
| `LOGIN_BACKOFF_THRESHOLD` / `LOGIN_BACKOFF_BASE_SECONDS` / `LOGIN_BACKOFF_MAX_SECONDS` | `3` / `1` / `30` | progressive per-account login backoff (Task 12) |
| `BREACHED_PASSWORD_CHECK_ENABLED` / `BREACHED_PASSWORD_TIMEOUT_SECONDS` | (unset = production-on) / `3` | HIBP breached-password check; fails closed when on and unreachable (Task 13) |
| `MFA_CHALLENGE_TTL_MINUTES` | `5` | lifetime of the post-password MFA challenge token (Task 14) |
| `MFA_ATTEMPT_LIMIT_PER_MINUTE` | `10` | per-user ceiling on second-factor attempts (TOTP or recovery code) per minute |
| `EMAIL_PROVIDER` | (empty) | `smtp` or `resend`; empty means "no provider" and the API reports that no email was sent |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_USERNAME` / `SMTP_PASSWORD` / `SMTP_FROM` / `SMTP_USE_TLS` | (empty / `587` / empty / empty / empty / `true`) | used when `EMAIL_PROVIDER=smtp` |
| `RESEND_API_KEY` / `EMAIL_FROM` | (empty) | used when `EMAIL_PROVIDER=resend` |
| `EMAIL_VERIFICATION_BASE_URL` / `PASSWORD_RESET_BASE_URL` | local Vite URLs | link targets; must be HTTPS in production |
| `GEMINI_TEXT_MODEL` | `gemini-3.8-flash` | model that writes answers (Phase 3); this default has not been verified against the live API (see Known limitations) |
| `TOP_K` | `5` | chunks retrieved per question, 1 to 20 (Phase 3) |
| `MIN_RELEVANCE_SCORE` | `0.2` | minimum cosine similarity to keep a chunk, -1 to 1 (Phase 3) |
| `MAX_QUESTION_LENGTH` | `1000` | longest question in characters (Phase 3) |

More optional tuning variables are listed (commented) in `.env.example`.

### About the relevance threshold
The index is `IndexIDMap2` wrapping `IndexFlatIP` over unit-length vectors, so every search score is a cosine similarity (1 = same direction, 0 = unrelated). That is why a threshold is meaningful here. The default 0.2 is a cautious guess, **not** a measured value (it could not be calibrated without a real Gemini key): it only removes clearly unrelated chunks. Try a few questions on your own documents and adjust `MIN_RELEVANCE_SCORE` if you see unrelated sources (raise it) or good questions answered with "couldn't find" (lower it).

## 7. How the safety checks work
- **Never trust the client.** Extension, MIME type, magic bytes (`%PDF`, ZIP `PK`), and "does it really open?" must all agree.
- **Size is enforced while reading** (a middleware stops oversized request bodies early; each file is copied in 64 KB pieces and aborted at the limit).
- **No user-controlled paths.** Files are stored as `storage/sessions/<session>/uploads/<uuid>.pdf|docx`; the user's filename is only a sanitized label.
- **DOCX is a ZIP**, so the ZIP directory is inspected first: max entries, max total unpacked size, max compression ratio. Nothing is unpacked to disk.
- **Index files are signed.** `index.faiss` and `chunks.json` (and the document list) get a `.sig` file using `INDEX_SIGNING_KEY`. A file with a missing/wrong signature is never loaded. Files copied from another session are refused too. No Python object-deserialization is used (a test enforces this).
- **Sessions are isolated** by folder. Another session's document ID returns 404 (not 403), so IDs can't be probed.
- **Accounts are isolated too.** In production a signed-in user can only use the `X-Session-ID` issued to them; someone else's session ID returns 403. In development the Day 1 anonymous-session behaviour is intentionally preserved.
- **Passwords and tokens are never stored in plain text.** Argon2id hashes passwords; refresh and one-time email tokens are stored as SHA-256 hashes. Access tokens are signed, short-lived and checked against the database on every protected request.
- **CSRF and reuse detection.** Double-submit CSRF protects all `/auth` state changes; replaying a rotated or revoked refresh token revokes the user's whole session family.
- **Secrets**: the Gemini key is only read from backend settings; it is never logged or placed in an error message.
- **Chat never bypasses the signature check.** The index is opened only through the same verified loader as uploads; a tampered or unsigned index gives `INDEX_INTEGRITY_FAILED` and Gemini is not called.
- **Calls search only the documents the caller owns**, across the login sessions of one account, and only return chunks of documents currently `ready`, so a deleted document's text can never reach Gemini.
- **Prompt-injection defence.** Retrieved text goes to Gemini between markers that contain a random per-request token, and the system instruction says it is untrusted data that must never be obeyed. A reply that echoes a marker, leaks a sentence/window of the instruction, or cites a source that was not retrieved is rejected before it reaches the browser. This makes attacks much harder but cannot make them impossible (see limitations).
- **Chat errors are clean.** Gemini's own error text is never forwarded; you only get fixed messages and an error code. A `/chat` body larger than about `MAX_QUESTION_LENGTH x 12` bytes is refused with 413 before it is parsed.

### What the code guarantees (and what it does not)

- **Signup is neutral and does not sign you in.** Every signup returns the same `201` body and creates no session or auth cookie, whether the address is new, already registered, or email delivery failed. Accounts must verify before login. Production never returns a verification or reset token; the hermetic browser test obtains it from a capture route that exists only in `backend/tests/e2e_server.py`.
- **Email tokens are atomic and single-use.** Verification consumes the token and marks the account verified in one repository transaction. Reset consumes the token, changes the password hash and revokes every session in one transaction. Tokens expire (`EMAIL_TOKEN_TTL_HOURS`, `PASSWORD_RESET_TTL_MINUTES`); wrong, expired or reused tokens get the same neutral failure.
- **Email links use fragments.** Verification and reset links carry the token as `#token=...`. The SPA reads it, strips it from the address bar immediately, and still accepts the legacy `?token=...` form during the transition. The backend never generates a query-string token.
- **Legacy `?token=` sunset (Batch 1 Task 18).** The query-string form is accepted only for links already delivered before the fragment migration. It **is proposed to stop being accepted after 2027-06-30 (proposed date, not owner-ratified)**: on that date the legacy branch in `frontend/src/auth/urlToken.js` (and its tests, including the Playwright legacy-link case) is removed, leaving fragment-only handling. Operators must not send or document `?token=` links after the sunset; any new email template, support reply or bookmark must use the `#token=...` form the backend already generates. There is no server-side toggle because token transport is a frontend concern -- the JSON body the SPA posts to `/auth/verify-email` and `/auth/reset-password` is unchanged.
- **Login throttling in layers.** Sliding-window (60-second) auth rate limits (session/client 30/min, peer IP 120/min, per email/token 10/min where applicable, global 300/min; the session bucket is a fairness subdivision that caller-supplied UUID rotation can reset, while the peer-IP, identity and global ceilings remain effective — see DEPLOYMENT.md, "Auth rate limiting behind the proxy") are joined by a progressive per-account backoff: after `LOGIN_BACKOFF_THRESHOLD` consecutive failed logins for one email, attempts are refused with `429` for `LOGIN_BACKOFF_BASE_SECONDS * 2^(failures-threshold)` seconds, capped at `LOGIN_BACKOFF_MAX_SECONDS`; a success resets the counter. Upload and chat limits are keyed by authenticated user (not per login session), so opening a second session does not multiply either allowance.
- **Breached passwords are refused (production).** Signup, password reset and password change check the new password against the HIBP range API by SHA-1 prefix only (k-anonymity; the password itself never leaves the server). Enablement is `BREACHED_PASSWORD_CHECK_ENABLED` (unset = on in production, off in development/tests); when on, an unreachable checker fails closed with `503 PASSWORD_CHECK_UNAVAILABLE`, and a breached password is refused with `400 BREACHED_PASSWORD` without consuming a reset token.
- **Optional TOTP MFA.** A signed-in user can enrol an authenticator-app code from the account panel (`POST /auth/mfa/enroll` -> `confirm`); the secret is stored only as AES-256-GCM ciphertext (`003_mfa.sql`, key derived from `JWT_SECRET`). With MFA enabled, a correct password returns `{mfa_required, mfa_token}` and no session or refresh cookie; `POST /auth/mfa/verify-login` exchanges the short-lived challenge plus a single-use TOTP code for a session. At enrolment confirmation the user receives 10 single-use recovery codes (shown once; only HMAC hashes are stored, `004_mfa_recovery_codes.sql`). After a correct password, one recovery code at `POST /auth/mfa/recovery-login` signs the user in, consumes that code, deletes the remaining recovery codes, disables MFA, revokes other sessions, and requires MFA re-enrolment. Regeneration (`POST /auth/mfa/recovery-codes/regenerate`) requires the password plus a current TOTP code and invalidates the old set. Warning: rotating `JWT_SECRET` makes TOTP secrets undecryptable (they are encrypted under a key derived from it) and recovery-code hashes stop matching, so MFA-enabled users must re-enrol — see `docs/RUNBOOK.md` §4 before rotating. Machine-readable `SECURITY_AUDIT` log lines record login, MFA, password, session-revocation, account-deletion and document-purge events (ids and outcome codes only -- never emails, passwords, tokens or document content).
- **Cookie names and paths.** Development uses `documind_refresh` (HttpOnly; Path=`REFRESH_COOKIE_PATH`, default `/auth`) and `documind_csrf` (readable; Path=`/`). Production uses `__Secure-documind_refresh` and `__Host-documind_csrf`, both `Secure`, with no `Domain` attribute. If a prefixed and a legacy cookie both arrive, the prefixed one wins. Logout and account deletion clear both the prefixed and legacy names with the paths they were set on.
- **Multi-session ownership and fail-closed chat.** A signed-in user is scoped to every login session the same account owns, so a re-login keeps documents. Another account can never list, read, delete or cite them (unknown or unowned IDs return `404`). If any owned session's signed registry or index is missing, corrupt, unloadable or dimension-mismatched, chat returns `503 SEARCH_UNAVAILABLE` instead of answering from a partial view.
- **Migration allow-list.** `read_plan()` lexes each migration and permits only `CREATE TABLE` and `CREATE [UNIQUE] INDEX` statements (with their normal modifiers). Any other statement, malformed SQL, empty plan or unsafe file rejects the *whole* plan. `scripts/migrate.py` validates the complete plan before opening a database connection, and `run_migrations()` re-validates before executing anything.
- **Bounded limits.** `MAX_QUESTION_LENGTH`, `TOP_K`, `MIN_RELEVANCE_SCORE`, file size/count, request-body middleware and the per-session/global chat and auth limiters bound work and cost. They are speed bumps, not a billing or denial-of-service guarantee.
- **Tests do not need live services.** From `backend`, run `.\.venv\Scripts\python.exe -m pytest -q -rs`. From `frontend`, run `npm test`, `npm run build`, and (when a browser is installed) `npm run test:e2e`. The E2E suite uses in-memory repositories, a temporary `STORAGE_DIR`, a local fake Gemini server and the test-only token capture. Live PostgreSQL/Neon, R2/Filebase, Gemini and Resend checks remain opt-in or skipped without credentials.

## 8. Deploying
The accepted deployment architecture is:

- **Frontend:** React + Vite on **Vercel**.
- **Backend:** FastAPI + Uvicorn/Gunicorn on **Render**, exactly one worker.
- **Database:** **Neon PostgreSQL** (pooled URL for the app, direct URL for migrations).
- **Document storage:** **Filebase** (private bucket, via the S3-compatible `r2` backend; Cloudflare R2 is the alternative); the Render disk is only a cache.
- **AI:** **Gemini** embeddings and answer generation.
- **Email:** **Resend** verification and password-reset delivery.

Everything about environment variables, the staged runbook, migration policy, verification
and troubleshooting is in **[DEPLOYMENT.md](DEPLOYMENT.md)**.

What the repository configures in code: `render.yaml`, `frontend/vercel.ts`,
`frontend/build-env.mjs`, and the backend startup validation.

What you must configure manually in dashboards: Render environment values and service
settings, Vercel Root Directory and environment variables, the Neon project and connection
strings, the R2 bucket and token, the Gemini key, and the Resend key plus verified sender.

The two build-time values on Vercel are `VITE_API_BASE_URL=/api` and
`RENDER_BACKEND_URL=https://<render-service-host>`. The second is read by
`frontend/vercel.ts`, which generates the `/api/*` rewrite; it is not exposed to the browser.
Vercel’s official documentation confirms `.mjs` programmatic configuration files and the
named `config` export. There is deliberately no `frontend/vercel.json` (Vercel allows one
configuration file).

## Known limitations
- **Live PostgreSQL/Neon is NOT verified.** No database URL or server was available here. The auth tests use a process-local repository only. Production startup requires both `DATABASE_URL` (pooled, app queries) and `DATABASE_URL_DIRECT` (direct, migrations); migrations are an explicit, operator-approved step and are **not** run on first connection or by health checks, but no real connection has been exercised.
- **Live email delivery is NOT verified.** No SMTP/Resend credentials were available. With `EMAIL_PROVIDER` empty, signup still works locally, but the public response stays neutral and never exposes whether delivery succeeded or an account already existed. The API never returns a verification or reset token; the local Playwright suite gets it from the test-only capture in `backend/tests/e2e_server.py`.
- **Gemini live API is NOT verified.** All RAG tests use local fakes; no real key was configured.
- **DOCX has no real pages.** Chunks carry `page_number: null` and a `paragraph_index` instead.
- **Scanned (image-only) PDFs are rejected** ("OCR not supported"). Password-protected PDFs are rejected too.
- PDF text comes from `pypdf`; complicated layouts (columns, tables) may extract in a slightly odd order.
- Each PDF chunk stays on one page, so very short pages produce short chunks.
- **Document storage depends on the backend mode.** With `STORAGE_BACKEND=r2` (the accepted production architecture) uploads, chunks and indexes persist in R2 and the Render disk is only a cache. With `STORAGE_BACKEND=local` (the disposable demo mode) the disk is ephemeral and documents disappear on restart, redeploy or idle spin-down. The UI keeps a conservative re-upload warning, which only applies to local mode.
- **Cold start:** the first visit after idle time takes about a minute; the site shows a "waking up" banner (see DEPLOYMENT.md 6.1).
- **Not hybrid search, no LangChain:** retrieval is vector-only (see "How the search really works").
- The in-process lock stripes, bounded deletion-gate registry (`ScopeGate`), worker registry and rate limiters assume **one server process** (the start command uses `--workers 1` on purpose). The registries are capped and evict only idle gates; capacity exhaustion is a `503 CAPACITY_EXCEEDED`, not unbounded growth. Multi-worker operation is rejected by the deployment assumptions because each process would have its own locks, gates and limits. See "Deletion, worker lifecycle and shutdown" in [DEPLOYMENT.md](DEPLOYMENT.md).
- **A BROKEN document scope is process-local.** After an ambiguous deletion outcome the session is refused with `503 SCOPE_INCONSISTENT` until the process restarts; there is no repair tool, and a restart does not automatically repair inconsistent artifacts.
- **Shutdown drains workers for a bounded time.** The accepted chain is Render’s 60 s shutdown window > Gunicorn’s 45 s graceful timeout > the app’s 30 s worker drain. A worker that outlives the drain is reported, not silently completed; Python threads cannot be cancelled.
- **Vercel configuration is documentation-verified, not platform-verified.** The official docs confirm `.mjs` programmatic config and the named `config` export; the deployed behavior is unverified until a real Vercel deployment.
- If a session's saved files fail their integrity check, the session must be re-created (clear the site's localStorage to get a new session).
- The session ID is not a password. In development, anyone holding an anonymous session ID can see that session's documents; in production a signed-in session is bound to its owning account, and an unknown/unowned document ID is `404`.
- **Single-turn chat.** Each question is answered alone ("what about the second one?" will not work). The on-screen history is not saved.
- **Prompt injection cannot be fully eliminated.** A cleverly written document could still influence the model. The marker, system-instruction fingerprint and citation checks reject clear failures, but they are pattern/consistency checks, not proof of semantic grounding. Check important facts in the cited source.
- **Sources are the retrieved context**, not a per-sentence proof of where each claim came from. When a citation is present, the code conditionally checks its filename/UUID/page/paragraph against the retrieved chunks; an answer with no citation claim is still possible, and a plausible but semantically wrong claim can pass. Mechanical validation is not semantic fact-checking.
- **DOCX answers have no page numbers** (the documents have no real pages), so their sources show the file name, a paragraph-based `section`, and an excerpt instead.
- **Retrieval is top-k over the whole session.** A question about *all* documents ("summarize everything") only sees the best `TOP_K` chunks.
- **`TOP_K` and the relevance threshold are not tuned**, and the configured default Gemini text model (`gemini-3.8-flash`, from `.env.example` and `backend/app/config.py`) was never tested against the real API.
- **Rate limits are only a speed bump.** `/chat` and uploads are limited per session and by one shared ceiling (Phase 4), counted in memory. Anyone with the website address can still spend Gemini quota up to that ceiling. See "Remaining security limitations" in DEPLOYMENT.md.
- **Sessions and indexes are never cleaned up automatically.**
- A question embedding that times out is reported as `AI_SERVICE_ERROR`; only the answer step reports `AI_TIMEOUT`.
