# DocuMind Deployment Guide

> This guide targets the approved free-tier-oriented stack (Render, Vercel, Neon, Filebase,
> Gemini, Resend; Cloudflare R2 is the alternative object store). No deployment was performed
> while writing it. Replace every `<...>`
> placeholder with the value from your own dashboard. Never commit real secrets, and never paste
> credentials into chat, tickets, logs, or documentation.

## Target stack

| Layer | Service | Notes |
|---|---|---|
| Backend | Render web service (Free plan) | Sleeps after ~15 minutes idle; cold start can take about a minute. Exactly one worker. |
| Frontend | Vercel Free | Static Vite build; the `/api/*` rewrite is generated from `RENDER_BACKEND_URL`. Vercel's docs confirm `.mjs` programmatic configuration and the named `config` export; actual platform consumption still requires deployment verification. |
| Database | Neon PostgreSQL | Autosuspends when idle; accounts, sessions and document ownership survive Render restarts. |
| Email | Resend (or SMTP on an allowed port) | Verified domain required for arbitrary recipients. |
| AI | Gemini | Embeddings and answer generation; no key in the frontend. |
| Storage | Filebase (S3-compatible, private bucket; Cloudflare R2 is the alternative) | `STORAGE_BACKEND=r2`; the Render disk (`STORAGE_DIR=/tmp/documind`) is only a disposable cache. |

## What survives and what does not

- **Survives:** accounts, sessions, refresh tokens, email tokens and document ownership rows in
  Neon; uploaded files, chunks and FAISS indexes in Filebase.
- **Lost on restart, redeploy, crash, or idle spin-down:** only the local object-storage cache in
  `STORAGE_DIR`. It is rebuilt from Filebase on demand.
- **If `STORAGE_BACKEND=local`** (disposable demo mode) the artifacts are lost on restart and
  the app logs a startup warning; Neon keeps the ownership rows, so the API hides documents
  whose artifacts are gone and chat reports `NO_DOCUMENTS`.
- With Filebase configured (`STORAGE_BACKEND=r2`), the UI does not need to tell users to
  re-upload after a restart.

## Backend environment variables (Render)

Configure these in the Render dashboard (the Blueprint declares the keys but no secret
values). `APP_ENV=production` makes the server refuse to start when a required value is
missing or still a placeholder. Names below were checked against `backend/app/config.py`,
`backend/app/startup_checks.py` and `backend/.env.example`.

### Core, CORS and startup
| Name | Required | Secret | Purpose |
|---|---:|---:|---|
| `APP_ENV` | yes | no | `production` enables startup checks, secure cookies, JSON logs and hides `/docs`. |
| `PYTHON_VERSION` | yes | no | Render runtime; full `x.y.z` (`3.11.11`). |
| `LOG_LEVEL` | no | no | Log verbosity (`INFO`). |
| `APP_VERSION` | no | no | Reported by `/health`; defaults to `1.0.0`. |
| `ALLOWED_ORIGINS` | yes | no | Exact frontend origin(s), comma-separated, no `*` and no trailing slash. `FRONTEND_ORIGIN` is accepted as an alias. |
| `INDEX_SIGNING_KEY` | yes | **yes** | HMAC key for registry/index artifacts; at least 32 characters. |
| `FORWARDED_ALLOW_IPS` | no | no | Uvicorn trusted proxy addresses; `127.0.0.1` in `render.yaml`. |

### Storage (S3-compatible: Filebase in production; Cloudflare R2 alternative)
| Name | Required | Secret | Purpose |
|---|---:|---:|---|
| `STORAGE_BACKEND` | yes | no | `r2` for persistent artifacts; `local` is a disposable demo mode. |
| `STORAGE_DIR` | yes | no | Writable local cache; `/tmp/documind` on Render (still required with object storage). |
| `R2_ACCOUNT_ID` | only for Cloudflare R2 with no explicit endpoint | no* | Cloudflare account ID; required only to derive the endpoint when `R2_ENDPOINT` is empty. Not required for Filebase, which uses an explicit endpoint. |
| `R2_ACCESS_KEY_ID` | when `STORAGE_BACKEND=r2` | **yes** | Object-storage credential (Filebase in production). |
| `R2_SECRET_ACCESS_KEY` | when `STORAGE_BACKEND=r2` | **yes** | Object-storage credential (Filebase in production). |
| `R2_BUCKET` | when `STORAGE_BACKEND=r2` | no* | Private bucket name. |
| `R2_ENDPOINT` | no | no* | Production (Filebase): `https://s3.filebase.io`, pinned in `render.yaml`. Overrides the derived `https://<account>.r2.cloudflarestorage.com`; must be HTTPS. |
| `R2_REGION` | no | no | `auto` for SigV4 signing; pinned in `render.yaml` and the code default. |
| `R2_REQUEST_TIMEOUT_SECONDS` | no | no | Defaults to 15. |
| `STORAGE_HEALTHCHECK_ENABLED` | no | no | Opt-in object-store probe at `GET /ready/storage`. **Defaults to `false`** (endpoint reports `disabled`); enable only deliberately after live verification. |
| `STORAGE_PROBE_TIMEOUT_SECONDS` | no | no | Bounded single-attempt probe timeout; default 3, allowed range (0, 15]. |
| `STORAGE_PROBE_CACHE_SECONDS` | no | no | Probe result cache (minimum 10s when enabled); default 60. |

\* Deployment-specific values are still kept in the dashboard rather than Git.

The `R2_*` names are retained for compatibility with the existing client. For
**Filebase**, set `R2_ENDPOINT=https://s3.filebase.io`, `R2_REGION=auto`,
`R2_BUCKET=documind-artifacts`, and `R2_ACCOUNT_ID` may be left empty (it is only used to
derive Cloudflare’s endpoint). If Render insists on a value for the declared variable, use a
non-secret placeholder such as `filebase`; it is unused when `R2_ENDPOINT` is set.

### Neon PostgreSQL
| Name | Required | Secret | Purpose |
|---|---:|---:|---|
| `DATABASE_URL` | yes | **yes** | Pooled Neon URL for application queries; must use `sslmode=require` when remote. |
| `DATABASE_URL_DIRECT` | yes | **yes** | Direct (non-pooler) Neon URL used only for migrations; never the pooled URL. |
| `DATABASE_CONNECT_TIMEOUT_SECONDS` | no | no | libpq connection deadline; default 10. |
| `DATABASE_POOL_TIMEOUT_SECONDS` | no | no | Pool acquisition timeout; default 10. |
| `DATABASE_CONNECT_MAX_ATTEMPTS` | no | no | Bounded pool-initialisation attempts; default 3. |
| `DATABASE_POOL_MIN_SIZE` | no | no | Minimum connections per repository pool; default 1. |
| `DATABASE_POOL_MAX_SIZE` | no | no | Maximum connections per repository pool; default 5. |
| `DATABASE_MIGRATION_STATEMENT_TIMEOUT_SECONDS` | no | no | Per-statement bound for the migration connection; default 300. |
| `DATABASE_ADVISORY_LOCK_TIMEOUT_SECONDS` | no | no | Maximum wait for the migration advisory lock; default 60. |

### Authentication, sessions and cookies
| Name | Required | Secret | Purpose |
|---|---:|---:|---|
| `JWT_SECRET` | yes | **yes** | HS256 access-token signing; at least 32 characters. Rotating it invalidates access/MFA-challenge tokens, makes TOTP secrets undecryptable and recovery-code hashes stop matching, requiring MFA re-enrolment — see `docs/RUNBOOK.md` §4 before rotating. |
| `ACCESS_TOKEN_TTL_MINUTES` | no | no | Default 15. |
| `REFRESH_TOKEN_TTL_DAYS` | no | no | Sliding refresh lifetime; default 30. |
| `SESSION_ABSOLUTE_TTL_DAYS` | no | no | Hard cap from session creation; default 90. |
| `REFRESH_ROTATION_GRACE_SECONDS` | no | no | Recent-rotation grace before reuse detection; default 10. |
| `REFRESH_COOKIE_PATH` | yes | no | `/api/auth` behind the Vercel `/api` rewrite; `/auth` otherwise. |
| `EMAIL_TOKEN_TTL_HOURS` | no | no | Verification link lifetime; default 24. |
| `PASSWORD_RESET_TTL_MINUTES` | no | no | Reset link lifetime; default 30. |
| `AUTH_IP_RATE_LIMIT_PER_MINUTE` | no | no | Per-client auth limit; default 30. |
| `AUTH_PEER_IP_RATE_LIMIT_PER_MINUTE` | no | no | Secondary per-peer-IP auth ceiling (bounds session-ID rotation); default 120. |
| `AUTH_EMAIL_RATE_LIMIT_PER_MINUTE` | no | no | Per-email/token limit; default 10. |
| `AUTH_GLOBAL_RATE_LIMIT_PER_MINUTE` | no | no | Shared auth ceiling; `render.yaml` sets 300. |
| `LOGIN_BACKOFF_THRESHOLD`, `LOGIN_BACKOFF_BASE_SECONDS`, `LOGIN_BACKOFF_MAX_SECONDS` | no | no | Progressive per-account login backoff after repeated failures; defaults 3 / 1 / 30. `render.yaml` pins these values. |
| `BREACHED_PASSWORD_CHECK_ENABLED`, `BREACHED_PASSWORD_TIMEOUT_SECONDS` | no | no | HIBP breached-password check; unset means on in production and off otherwise (explicit true/false wins), timeout default 3 s. `render.yaml` pins enabled=true. When on and unreachable, password changes fail closed (503). |
| `MFA_CHALLENGE_TTL_MINUTES` | no | no | Lifetime of the post-password MFA challenge token; default 5. `render.yaml` pins 5. |
| `MFA_ATTEMPT_LIMIT_PER_MINUTE` | no | no | Per-user ceiling on second-factor attempts (TOTP or recovery code) per minute; default 10. |
| `EMAIL_VERIFICATION_BASE_URL` | yes | no | Must be HTTPS in production. |
| `PASSWORD_RESET_BASE_URL` | yes | no | Must be HTTPS in production. |

### Email
| Name | Required | Secret | Purpose |
|---|---:|---:|---|
| `EMAIL_PROVIDER` | yes | no | `resend` (recommended) or `smtp`; `console` is forbidden in production. |
| `RESEND_API_KEY` | when Resend | **yes** | Resend HTTPS API key. |
| `EMAIL_FROM` | yes | no | Verified sender, e.g. `DocuMind <noreply@your-domain>`. |
| `DEV_PRINT_EMAIL_TOKENS` | no | no | Must remain `false` in production. |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM`, `SMTP_USE_TLS` | SMTP mode only | password is **secret** | Alternative to Resend; Render blocks SMTP ports 25/465/587. |

### Gemini
| Name | Required | Secret | Purpose |
|---|---:|---:|---|
| `GOOGLE_API_KEY` | yes | **yes** | Gemini access; `GEMINI_API_KEY` is accepted as an alias. |
| `GEMINI_EMBEDDING_MODEL` | no | no | Default `gemini-embedding-001`. |
| `GEMINI_TEXT_MODEL` | no | no | Answer model; verify the configured model against the live API. |
| `EMBEDDING_DIMENSIONS` | no | no | Default 768; must match the saved FAISS index or documents must be re-uploaded. |
| `EMBEDDING_BATCH_SIZE` | no | no | Default 100. |
| `EMBEDDING_MAX_RETRIES` | no | no | Default 5. |
| `TOP_K` | no | no | Default 5. |
| `MIN_RELEVANCE_SCORE` | no | no | Default 0.2. |
| `GENERATION_TIMEOUT_SECONDS` | no | no | Default 40. |
| `QUERY_EMBEDDING_TIMEOUT_SECONDS` | no | no | Default 15. |
| `QUERY_EMBEDDING_MAX_RETRIES` | no | no | Default 1. |
| `MAX_OUTPUT_TOKENS` | no | no | Default 2048. |

### Limits, processing, deletion and workers
| Name | Required | Secret | Purpose |
|---|---:|---:|---|
| `MAX_FILE_SIZE_MB` | no | no | `render.yaml` sets 4 for the Vercel proxy envelope. |
| `MAX_FILES_PER_UPLOAD` | no | no | `render.yaml` sets 1. |
| `MAX_DOCUMENTS_PER_SESSION` | no | no | Default 20. |
| `MAX_PDF_PAGES` | no | no | Default 300. |
| `MAX_EXTRACTED_CHARS` | no | no | Default 2,000,000. |
| `DOCX_MAX_ZIP_ENTRIES` | no | no | Default 1000. |
| `DOCX_MAX_UNCOMPRESSED_MB` | no | no | Default 100. |
| `DOCX_MAX_COMPRESSION_RATIO` | no | no | Default 100. |
| `CHUNK_SIZE`, `CHUNK_OVERLAP` | no | no | Defaults 1000 / 200. |
| `PROCESSING_TIMEOUT_MINUTES` | no | no | Stale-processing recovery; default 15. |
| `MAX_CONCURRENT_PROCESSING_JOBS` | no | no | Bounded concurrent background document-processing jobs per process; default 2. |
| `DELETE_BARRIER_TIMEOUT_SECONDS` | no | no | Deletion wait bound; default 75 (below the 120 s deployment timeout). |
| `DELETE_DB_CONFIRM_TIMEOUT_SECONDS` | no | no | DB confirmation bound; default 10. |
| `WORKER_SHUTDOWN_TIMEOUT_SECONDS` | no | no | Shutdown drain bound; `render.yaml` sets 30. Gunicorn uses `--graceful-timeout 45`. |
| `MAX_QUESTION_LENGTH` | no | no | Default 1000. |
| `CHAT_RATE_LIMIT_PER_MINUTE` | no | no | Default 10. |
| `GLOBAL_AI_RATE_LIMIT_PER_MINUTE` | no | no | Default 60. |
| `UPLOAD_RATE_LIMIT_PER_MINUTE` | no | no | Default 10. |

### Which values are secret?

Dashboard-only, never Git: `DATABASE_URL`, `DATABASE_URL_DIRECT`, `JWT_SECRET`,
`INDEX_SIGNING_KEY`, `GOOGLE_API_KEY`, `RESEND_API_KEY`, `SMTP_PASSWORD`,
`R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`. R2 account/bucket values and all origins/URLs
are deployment-specific but not credentials; they are still set in the dashboard.

The Blueprint also sets these non-secret values, so you do not type them by hand:
`STORAGE_BACKEND=r2`, `STORAGE_DIR=/tmp/documind`,
`R2_ENDPOINT=https://s3.filebase.io`, `R2_REGION=auto`,
`MAX_FILE_SIZE_MB=4`, `MAX_FILES_PER_UPLOAD=1`, `AUTH_GLOBAL_RATE_LIMIT_PER_MINUTE=300`,
`LOGIN_BACKOFF_THRESHOLD=3`, `LOGIN_BACKOFF_BASE_SECONDS=1`, `LOGIN_BACKOFF_MAX_SECONDS=30`,
`BREACHED_PASSWORD_CHECK_ENABLED=true`, `BREACHED_PASSWORD_TIMEOUT_SECONDS=3`,
`MFA_CHALLENGE_TTL_MINUTES=5`,
`WORKER_SHUTDOWN_TIMEOUT_SECONDS=30`, `FORWARDED_ALLOW_IPS=127.0.0.1`. Leave them as committed
unless you deliberately re-test the proxy upload path; the backend remains authoritative over
the frontend defaults. `APP_VERSION` keeps its built-in default and does not need to be set.

Never set `EMAIL_PROVIDER=console` or `DEV_PRINT_EMAIL_TOKENS=true` in production.

## Vercel environment variables

Configure these in the Vercel project (Root Directory: `frontend`).

| Name | Required | Secret | Purpose |
|---|---:|---:|---|
| `VITE_API_BASE_URL` | yes | no | Must be exactly `/api` in production. Baked into the browser bundle and enforced by `frontend/build-env.mjs`. |
| `RENDER_BACKEND_URL` | yes | no | Render HTTPS **origin only** (no path). Read at build time by `frontend/vercel.ts`; never shipped to the browser. |
| `NODE_VERSION` | no | no | Only if Vercel's default Node does not satisfy `^20.19.0 || >=22.12.0`. |
| `VITE_MAX_FILE_MB` | no | no | Client-side display/early validation only; the backend enforces the real limit. |
| `VITE_MAX_FILES` | no | no | Same as above. |

`VITE_API_BASE_URL` and `RENDER_BACKEND_URL` are used at **build time**; changing either
requires a new Vercel deployment.

- `VITE_API_BASE_URL` must be exactly `/api` (a trailing slash is normalized). A Vercel build
  fails early if it is missing or is a full backend URL, because the browser bundle would
  either have no API address or would break the same-origin cookie flow.
- `RENDER_BACKEND_URL` must be the Render origin only, with `https://` and no path. A Vercel
  build fails early if it is missing, not HTTPS, or still contains a placeholder.
- The rewrite keeps browser requests same-origin under `/api`, so the `HttpOnly` refresh
  cookie stays first-party. The backend must use `REFRESH_COOKIE_PATH=/api/auth`.

### Vercel configuration mechanism (verified against official docs)

The repository keeps one programmatic configuration entry point at `frontend/vercel.ts` —
Vercel's supported programmatic configuration filename (the static alternative is
`vercel.json`; exactly one project configuration file is allowed) — and deliberately has
no `vercel.json`. All logic lives in `frontend/vercel.config.mjs` (plain JavaScript,
unit-tested directly), which `vercel.ts` imports and re-exports as
`export const config = buildConfig()`. An earlier revision incorrectly assumed
`vercel.mjs` itself was a recognised configuration filename; that file no longer exists —
`vercel.config.mjs` is a logic module, not a configuration filename.

`@vercel/config` is optional: the docs describe it as the source of types and helpers. The
current plain-JavaScript logic module imports nothing, so no dependency is required.

The project Root Directory must be `frontend` (where `vercel.ts`, `package.json` and the
Vite app live). That is a Vercel dashboard setting and must be confirmed there before
deploying. Actual platform behavior is still confirmed only by a real deployment.

## Neon setup

1. Create a Neon project in a region close to Render.
2. Create or choose a **dedicated deployment branch** (see the branch recommendation below).
3. Open **Connect** and copy two connection strings:
   - **Pooled** URL (host contains `-pooler`) → Render `DATABASE_URL`.
   - **Direct** URL (no `-pooler`) → Render `DATABASE_URL_DIRECT`.
4. Both URLs must include `sslmode=require` (or `sslmode=verify-full`). The app accepts the
   existing `require` form but upgrades every remote connection to effective
   `sslmode=verify-full`: the server certificate chain and hostname are verified. An explicit
   `sslrootcert` in the URL is preserved; otherwise libpq's system trust store is used.
   Neon's default `channel_binding=require` is fine.
5. Never paste the URLs into a commit, document, chat, or log.

### Pooled versus direct

- **Pooled** (`-pooler`): PgBouncer in transaction mode. Best for the running app because it
  multiplexes many short-lived connections. The app uses a small async pool per repository.
- **Direct** (no `-pooler`): a normal PostgreSQL session. **Required** for migrations:
  the session-level advisory lock is only guaranteed on a direct connection.
- **Connection budget:** each Render process runs two repository pools (auth and documents).
  Per process the runtime ceiling is `2 × DATABASE_POOL_MAX_SIZE`; with `W` Gunicorn
  workers and `I` instances the runtime ceiling is
  `2 × DATABASE_POOL_MAX_SIZE × W × I`. The approved migration command adds one direct,
  non-pooled session per concurrent run (`M`), so the total ceiling is
  `(2 × DATABASE_POOL_MAX_SIZE × W × I) + M`. The deployed defaults are
  `DATABASE_POOL_MAX_SIZE=5`, `W=1`, `I=1`, `M=1`: a ceiling of 11 connections.
  Treat that as an arithmetic budget only: raise any value only after verifying the Neon
  plan/branch connection limit in the Neon console. This repository does not claim that a
  particular plan supports a given budget. Use the pooled endpoint for `DATABASE_URL`;
  the direct endpoint is used only by the approved migration command.
- `DATABASE_URL_DIRECT` must always be the direct URL. Never point it at the pooled host,
  even if the direct host is temporarily unreachable: production startup fails without it.
- The Render build and start commands do **not** run migrations. They are a separate,
  operator-approved step that must use `DATABASE_URL_DIRECT` (see “Database migrations”).
- Application startup, lazy pool creation, and `/ready` do **not** apply migrations.
  Repository pools only open PostgreSQL connections for application queries; `/ready`
  only pings the database and checks that the required tables exist. Schema changes
  occur only through the explicit, operator-approved `scripts/migrate.py --apply`
  command described below.

### Branch recommendation

No non-secret project metadata in this repository identifies a previously prepared Neon project or
branch. The only place a branch could be encoded is the connection string in `backend/.env`, which
this review did not read.

- If you already have a **dedicated deployment branch** (for example `production`), reuse it.
- Otherwise create a **new deployment branch** (for example `production`) from the current `main`
  branch. Do not point production at a branch used for local tests or experiments.
- Keep local/test branches separate so test rows and schema experiments never reach the deployed
  app.

## S3-compatible object storage setup (Filebase production; Cloudflare R2 alternative)

The backend uses a generic S3-compatible client; the `R2_*` variable names are retained.
Filebase is the configured production provider (`render.yaml` pins its endpoint and
`R2_REGION=auto`); Cloudflare R2 remains a supported alternative.

### Filebase (this deployment)

1. Create the bucket `documind-artifacts` and keep it **private**: no public bucket access and
   no public custom domain. Documents are served only through the authenticated DocuMind API.
2. Create an access key with object read/write permission for that bucket.
3. In the Render dashboard set:
   - `STORAGE_BACKEND=r2`
   - `STORAGE_DIR=/tmp/documind` (writable, disposable cache)
   - `R2_ENDPOINT=https://s3.filebase.io`
   - `R2_REGION=auto`
   - `R2_BUCKET=documind-artifacts`
   - `R2_ACCESS_KEY_ID` and `R2_SECRET_ACCESS_KEY` (**secrets**)
   - `R2_ACCOUNT_ID` may be left empty: with an explicit endpoint it is not required.
4. **CORS is not required:** the browser never calls Filebase directly; the backend proxies
   every artifact operation. Add CORS only if direct browser access or signed URLs are added.
5. Credentials stay server-side. Rotate the key immediately if it is exposed.
6. **Free-tier limits:** 5 GB pooled storage and 1 bucket. The egress allowance is documented
   inconsistently (the pricing page says free object egress; the service-limits page says
   5 GB/month) - confirm it in the console. At the cap the account becomes **read-only** and
   downloads may return 403 until the next month or an upgrade; the free tier has no overage
   charge. No inactivity pause is documented.
7. **Persistence check:** upload a document, restart Render, then confirm the document is still
   listed and answerable. Also confirm an unauthenticated request to the bucket is denied.
8. **Rollback:** keep the bucket objects. Redeploy the previous Render build if the app change
   is at fault. Switching `STORAGE_BACKEND=local` is a disposable demo fallback, **not** a
   durability rollback; do not delete the bucket unless you intend to lose the documents.

### Cloudflare R2 (alternative)

1. Create a bucket and keep it private.
2. Create an R2 API token scoped to that bucket with object read/write permission.
3. Set `STORAGE_BACKEND=r2`, `STORAGE_DIR=/tmp/documind`, `R2_ACCOUNT_ID`,
   `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY` and `R2_BUCKET`. Leave `R2_ENDPOINT` empty to
   derive the Cloudflare endpoint from the account ID; `R2_REGION` defaults to `auto`.
4. CORS is not required for the current architecture.
5. With credentials available, verify with `pytest tests/test_r2_integration.py` after setting
   `RUN_OBJECT_STORE_INTEGRATION=1` (skipped otherwise).

### Running the opt-in live object-store test (separate explicit approval required)

The live Filebase/R2 test in `backend/tests/test_r2_integration.py` is **disabled by
default** and must only be run in a separate, explicitly owner-approved window. The
gate is exact-match: `RUN_OBJECT_STORE_INTEGRATION` must be precisely `1` (unset,
empty, whitespace-padded, `true`, `yes` or any other value stays skipped, and
blank/whitespace-only credentials count as missing). The rest of the suite runs offline
fakes and proves nothing about the real provider.

1. **Inject credentials through a secure mechanism only** — your shell environment
   populated from a secret manager, or the host's secret store. **Never** commit them,
   paste them into chat/tickets/logs, or write them into `backend/.env` (the test
   harness ignores that file by design; production values belong in the dashboard).
   Variable **names** involved (set them in your secure shell, values never shown here):
   `RUN_OBJECT_STORE_INTEGRATION`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`,
   `R2_BUCKET`, `R2_ENDPOINT`, `R2_REGION`, `R2_ACCOUNT_ID` (Cloudflare derivation
   only; not needed for Filebase).
2. Run **only** that file from `backend/` (PowerShell syntax shown; POSIX `export`
   equivalents are identical in spirit):

   ```powershell
   $env:RUN_OBJECT_STORE_INTEGRATION = "1"
   # $env:R2_ACCESS_KEY_ID = <set from your secret manager>
   # $env:R2_SECRET_ACCESS_KEY = <set from your secret manager>
   # $env:R2_BUCKET = <set from your secret manager>
   # $env:R2_ENDPOINT = "https://s3.filebase.io"
   # $env:R2_REGION = "auto"
   .\.venv\Scripts\python.exe -m pytest tests/test_r2_integration.py -q -rs
   ```

   Expected (a prediction from the test count, not an executed live run) with the gate
   satisfied: the offline tests pass and the live roundtrip passes (19 passed). Without
   the gate: 18 passed, 1 skipped. The live test uploads
   one tiny synthetic object under a random-UUID key, re-reads it with a fresh client,
   verifies SHA-256, and deletes it in a `finally` block.
3. **Record only the outcome class** (pass, or the HTTP status class on failure) and
   the date in `INTEGRATION_TEST_REPORT.md`. Never record response bodies, headers,
   signed URLs or credential values. Then unset the variables
   (`Remove-Item Env:RUN_OBJECT_STORE_INTEGRATION` etc.).

### HTTP failure classification and retry behaviour (tested offline)

The client (`backend/app/storage/r2.py`) maps provider responses as follows; all rows
are covered by fake-transport tests, not by live runs:

| Response | Behaviour |
|---|---|
| 401 / 403 | No retry. `ObjectStoreError` with the status preserved, generic message |
| 404 on GET | `ObjectNotFound` (subclass of `ObjectStoreError`, status 404) |
| 404 on DELETE | Treated as success: the object is already in the desired state |
| 429 / 500 / 502 / 503 / 504 | GET/DELETE retried up to 3 attempts total (0.2s, 0.4s backoff); then `ObjectStoreError` with the last status |
| Network error / timeout | GET/DELETE: same bounded retries, then one generic "could not be reached" error |
| Any other status | Returned immediately as `ObjectStoreError` with that status |

PUT is deliberately **not** retried: the bytes may already have been stored despite a
lost response, and blindly re-sending under throttling amplifies load. Callers that need
durability re-run the whole idempotent persist operation (same keys, same bytes), which
the artifact layer's compensation/read-back logic already handles safely.

**A 403 does not uniquely mean "wrong permissions".** It can equally indicate a SigV4
signing-region mismatch (`R2_REGION`), endpoint/addressing incompatibility (this client
uses path-style `{endpoint}/{bucket}/{key}`), bucket policy, or an access-key permission
problem. Investigate all four before changing credentials. Provider response bodies are
never surfaced in exceptions or logs — diagnostics carry the status code only.
Private-bucket enforcement, any bucket versioning/lifecycle support on the actual
Filebase plan, SigV4 region acceptance, and path-style addressing remain unverified
until an approved live check; offline fake-transport tests prove none of them.

## Email setup (Resend Free)

1. In the Resend dashboard, open **Domains** and confirm the domain status is **Verified**.
2. Set `EMAIL_FROM` to an address on that exact verified domain or subdomain.
3. Confirm the API key has sending permission.
4. Check **Usage** for the current free quota. Over-quota sends fail.
5. The shared `resend.dev` test sender can only deliver to the email address on your Resend
   account. Arbitrary recipients require a verified domain.

A domain mismatch or unverified domain usually appears as a provider rejection. DocuMind reports
`email_sent: false` and a blocker code instead of claiming delivery. Login then returns
`403 EMAIL_NOT_VERIFIED`.

## Render deployment

1. Create a Blueprint or web service from the repository. The Blueprint file is `render.yaml`.
2. Root directory: `backend`.
3. Build command: `pip install -r requirements.txt -c constraints.txt`
4. Start command:
   `gunicorn app.main:app -k uvicorn.workers.UvicornWorker --bind 0.0.0.0:$PORT --workers 1 --timeout 120 --graceful-timeout 45 --keep-alive 2`
5. Health check: `/ready`. Liveness is also available at `/health`.
6. Set every `sync: false` value in the dashboard **before** the first deploy.
7. Do **not** run migrations from the build. After separate approval, follow
   “Database migrations”.
8. Confirm `/ready` returns 200. If Neon is suspended, the first check may be slow; retry.

Dependency installs are reproducible: `backend/constraints.txt` pins the important transitive
packages (compiled wheels and the auth/HTTP stack) to the versions tested on Python 3.11. Update
a pin only together with a full test run. `backend/requirements-dev.txt` adds `pytest` for local
development and is never used by the Render build.

Render Free limitations:

- 0.1 CPU, 512 MB RAM, one instance, 750 instance hours/month.
- No shell or one-off jobs on the free plan.
- Ephemeral filesystem: `/tmp/documind` is a writable but disposable **cache**. With R2 configured, losing it does not lose durable documents; in local mode it is the only copy.
- Sleeps after ~15 minutes idle; cold starts can take about a minute.
- Outbound SMTP ports 25/465/587 are blocked.

## Vercel deployment

1. Create a Vercel project with **Root Directory** `frontend`.
2. Framework preset: Vite. Install, build and output are pinned in the returned
   config (`npm ci`, `npm run build`, `dist`, defined in `frontend/vercel.config.mjs`
   and re-exported by `frontend/vercel.ts`) — leave dashboard command overrides
   unset (or set identically) so the file and dashboard cannot diverge.
3. Set `VITE_API_BASE_URL=/api` for Production (and Preview if you test preview URLs).
4. Set `RENDER_BACKEND_URL=https://<render-service-host>` for Production (and Preview).
   Use the Render origin only, for example `https://documind-api-abc1.onrender.com`.
   `frontend/vercel.ts` reads it and generates the `/api/*` rewrite at build time.
5. Deploy. If `RENDER_BACKEND_URL` is missing/invalid or `VITE_API_BASE_URL` is not `/api`,
   the build fails with a clear message instead of publishing a broken site.
6. Test `https://<vercel-domain>/api/health`. It must return the backend health JSON.
7. The SPA fallback (`/(.*)` -> `/index.html`) is generated after the `/api` rewrite; keep that
   order when changing `vercel.config.mjs`.
8. If you use Preview deployments, add each preview origin to `ALLOWED_ORIGINS` and set both
   Vercel variables for the Preview environment, or auth will fail there.

### Frontend security headers

`frontend/vercel.ts` also emits response headers for every path:

- `Content-Security-Policy` restricts scripts/styles/images/fonts/connections to the same
  origin. `style-src` includes `'unsafe-inline'` because React components use inline style
  attributes. Browser API calls are same-origin under `/api`; do not add a cross-origin API
  base without extending `connect-src`.
- `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`,
  `Referrer-Policy: strict-origin-when-cross-origin`, and a restrictive
  `Permissions-Policy`.
- `Strict-Transport-Security` is emitted only when `VERCEL_ENV=production`. It deliberately
  omits `includeSubDomains`; add that only after every related subdomain is verified to serve
  HTTPS.

There must be **one** Vercel configuration file. `frontend/vercel.ts` is the source of truth;
do not add a static `vercel.json` next to it. It would conflict with the programmatic config.

### Once Render gives you the URL

The Render host name only exists after the first deploy. Then do these four things:

1. Vercel → Project → Settings → Environment Variables → Production (and Preview if used):
   `RENDER_BACKEND_URL=https://<render-service-host>`.
2. Vercel: `VITE_API_BASE_URL=/api`.
3. Render: `ALLOWED_ORIGINS=https://<vercel-domain>` (the exact origin, no path or slash).
4. Render: `EMAIL_VERIFICATION_BASE_URL=https://<vercel-domain>/verify-email` and
   `PASSWORD_RESET_BASE_URL=https://<vercel-domain>/reset-password`.

Redeploy Vercel (build-time values changed) and Render (runtime values changed). Until step 1 is
done, the Vercel build intentionally fails rather than deploying a placeholder destination.

## Database migrations

Migrations are a **separate, explicitly approved operator action**. They are deliberately not
part of the Render build command or start command.

### Policy

- Files, in filename order: `backend/migrations/001_auth.sql`,
  `backend/migrations/002_documents.sql`, `backend/migrations/003_mfa.sql` and
  `backend/migrations/004_mfa_recovery_codes.sql`
  (the MFA tables are required by the current auth repository's readiness check;
  whether any given database has applied them is determined only by running the
  status command below against that database — this repository contains no
  evidence of applied state on any live Neon database; `003_mfa.sql` and
  `004_mfa_recovery_codes.sql` must be included in the release and applied in
  filename order (001–004) through the approved migration procedure below).
- They are additive and idempotent (`CREATE TABLE IF NOT EXISTS`, `CREATE INDEX IF NOT EXISTS`)
  and recorded in the `schema_migrations` ledger. Destructive statements are refused.
- Use **only** `DATABASE_URL_DIRECT` (the direct, non-pooler Neon URL). Never use the pooled
  `DATABASE_URL`. `scripts/migrate.py` validates this before connecting; a missing, blank,
  placeholder, non-TLS or `-pooler` URL exits with code 2.
- Runners serialize on a PostgreSQL **session** advisory lock (`MIGRATION_LOCK_KEY` in
  `backend/app/migrations.py`), which the direct endpoint is required to guarantee. Lock
  acquisition is a bounded `pg_try_advisory_lock` loop (`DATABASE_ADVISORY_LOCK_TIMEOUT_SECONDS`,
  default 60), so it can never wait forever.
- Migration statements run with an explicit `statement_timeout`
  (`DATABASE_MIGRATION_STATEMENT_TIMEOUT_SECONDS`, default 300) on the dedicated direct
  connection.
- Each new migration row stores the SHA-256 checksum of the normalized UTF-8 migration file.
  If an already-applied file has changed, the runner refuses to apply anything and does not
  modify the ledger: restore the original file or add a new forward migration.
- Do not write destructive down-migrations. Fix a bad migration with a new forward migration.

### Status check, apply and post-check (requires approval and Neon access)

```powershell
cd backend
.\.venv\Scripts\python.exe scripts\migrate.py          # status: prints the plan and pending migrations
.\.venv\Scripts\python.exe scripts\migrate.py --apply  # ONLY after explicit approval
.\.venv\Scripts\python.exe scripts\migrate.py          # after: expect "All migrations are already applied."
```

Status mode (without `--apply`) still connects to Neon and acquires the advisory lock
so its decision is serialized with an apply run, but it is read-only with respect to
the database: it checks whether `schema_migrations` exists and, when it does, reads
its version rows. It never creates or alters the ledger and never executes migration
SQL. If the ledger is absent, all known migrations are reported as pending. With
`--apply`, the command creates the ledger when necessary, applies pending migrations
in filename order, and records each applied migration in the ledger under the same
advisory lock. There is no migration step in a normal Render build.

### Checksum baseline for a legacy ledger (separate approval required)

A ledger created before checksum support has no `checksum` column. The runner reads it,
warns, and never ALTERs it or backfills old rows automatically; newly applied rows are
recorded in the legacy format. To adopt checksum protection, treat it as a separate,
reviewed database change:

1. Confirm the current migration files are the exact revision that was originally applied
   (compare the deployment commit; do not baseline a file you have since edited).
2. Generate the expected values with a read-only command:
   ```powershell
   cd backend
   .\.venv\Scripts\python.exe -c "from app.migrations import plan_checksums; import json; print(json.dumps(plan_checksums(), indent=2, sort_keys=True))"
   ```
3. After explicit approval and a restorable backup, run a reviewed transaction that adds
   `checksum TEXT` to `schema_migrations` and sets each existing row's checksum from that
   output. Do not change `version` or `applied_at`.
4. Re-run `scripts/migrate.py` in status mode. It must report all migrations applied and
   must no longer print the missing-baseline warning.

This repository does not perform steps 3 automatically and does not ship a command that
rewrites production migration rows.

### No automatic migration path

Pool creation (`_get_pool`), application startup, and `/ready` do not call
`run_migrations()`. Pool initialization only opens and retries PostgreSQL pool
connections; `/ready` only pings the database and verifies that required tables
exist. The only application code path that applies migrations is the explicit
operator-approved `scripts/migrate.py --apply` command above.

### Before the first production migration (mandatory)

Create a restorable point **before** running `scripts/migrate.py --apply`:

1. In the Neon Console, create a **backup / restore point** (or a dedicated snapshot or branch)
   for the deployment branch. Use the feature available on your Neon plan. This guide does not
   create, reset or modify any Neon branch for you.
2. Record the restore point’s name or ID, timestamp and branch in private deployment notes.
   Do not commit project identifiers you consider sensitive.
3. Confirm how to restore it: Neon restores a branch from the chosen point. Rehearse on a
   non-production branch if possible.
4. Only then run the first production migration. If it fails, stop and restore the point before
   retrying; do not layer another migration on a half-applied schema.

A backup is mandatory because an application rollback does not undo schema changes or restore
deleted rows.

## Upload size and proxy timeout

- Vercel documents a **120-second** timeout for external rewrites. The app's upload timeout is
  longer, but the proxy timeout is the effective limit.
- Local development defaults to 10 MB per file and 5 files per upload. Do **not** copy those
  values into production without testing.
- `render.yaml` sets the proxy-safe envelope `MAX_FILE_SIZE_MB=4` and
  `MAX_FILES_PER_UPLOAD=1`. A production frontend build also defaults to 4 MB / 1 file, so the
  browser and the API agree. `VITE_MAX_FILE_MB` / `VITE_MAX_FILES` can override the frontend
  defaults, but the backend remains authoritative.
- The startup check logs a warning (not a hard failure) if production runs with limits above
  4 MB / 1 file.
- Test 4 MB, then 8 MB, then 10 MB PDFs through the Vercel URL.
  - `413` / `FUNCTION_PAYLOAD_TOO_LARGE` → lower the size limit.
  - `ROUTER_EXTERNAL_TARGET_ERROR` after ~120 s → lower the size or reduce Gemini timeouts.

## Auth rate limiting behind the proxy

- Auth requests are limited four ways (all sliding 60-second windows; counters are
  in-memory and process-local): session/client bucket (30/min,
  `AUTH_IP_RATE_LIMIT_PER_MINUTE`), peer-IP bucket (120/min,
  `AUTH_PEER_IP_RATE_LIMIT_PER_MINUTE`), per-email/token bucket (10/min,
  `AUTH_EMAIL_RATE_LIMIT_PER_MINUTE`, only where the endpoint supplies an email/token
  identity), and one shared global authentication ceiling (300/min,
  `AUTH_GLOBAL_RATE_LIMIT_PER_MINUTE`).
- The session/client bucket uses a valid canonical `X-Session-ID` (UUIDv4) when present and
  falls back to the direct peer IP when it is missing or malformed. This avoids putting
  every user behind the Vercel -> Render proxy into one tiny bucket, but it is a fairness
  subdivision, not a rotation-resistant ceiling: a caller who rotates UUIDv4 session IDs
  gets a fresh session bucket each time. Rotation does **not** bypass the other independent
  controls — the peer-IP, per-email/token (where applicable) and global ceilings still
  apply, joined by per-account login backoff. The effective rotation-resistant ceilings are
  therefore 120/min per peer IP, 10/min per email/token, and 300/min globally; the 30/min
  session bucket must not be read as a reliable per-user limit. Forwarded headers are never
  read by the application code itself.
- `render.yaml` sets `FORWARDED_ALLOW_IPS=127.0.0.1` instead of Render's Python default of
  `*`. This is deliberately conservative:
  - If Render's proxy connects from loopback, Uvicorn extracts the rightmost untrusted
    `X-Forwarded-For` entry (spoof-resistant).
  - If Render's proxy connects from a non-loopback address, Uvicorn ignores forwarded headers
    entirely and `request.client.host` stays the proxy address. This is still spoof-resistant,
    but the real client IP may not be available.
  - Render does not document the proxy's source address, so the exact case cannot be verified
    from this repository. The app does not depend on the real IP for authorization.
- Refresh, logout and the MFA step endpoints do not use an email bucket: they carry no
  email address, and a shared constant key would throttle all users together. They remain
  covered by the session/client, peer-IP and global buckets (and, for MFA steps, the
  per-user MFA attempt limiter).
- Limiters are in-memory and process-local. `--workers 1` keeps the ceilings exact; scaling
  to more workers or instances multiplies them and splits the counters, so shared-state
  rate-limit coordination would be required before any multi-worker/multi-instance
  deployment. A restart resets the counters.

## Deletion, worker lifecycle and shutdown

This section describes what the code actually guarantees and what it does not. Do not
treat it as a production-readiness statement.

### Deletion lifecycle and ordering

A document DELETE (`DELETE /documents/{id}`) runs in this order:

1. **Deletion barrier.** The per-session `ScopeGate` takes its exclusive side after all
   in-flight activity leases have drained. Intents queue FIFO, and new activity waits
   behind a pending deletion (writer preference). `DELETE_BARRIER_TIMEOUT_SECONDS`
   (default 75) bounds the wait; on timeout the API returns `409 DOCUMENT_BUSY` and
   nothing is mutated.
2. **Ownership confirmation.** The DB row is re-read under the barrier with a bounded
   `SELECT ... FOR UPDATE` (`DELETE_DB_CONFIRM_TIMEOUT_SECONDS`, default 10).
3. **Non-mutating preflight.** The authoritative signed registry, the document entry,
   `file_type`, the expected object key and the chunks/index pair are validated before
   the local cache is touched. Missing authoritative registry/entry or a mismatch fails
   closed.
4. **Durable snapshot.** The exact artifact key set and upload bytes are read from the
   authoritative store (R2 in production, the session folder locally) and the disposable
   cache is reconciled to it.
5. **Artifact deletion.** A tracked executor worker removes the document from the registry,
   the vector index, the upload and the mirrored store.
6. **Artifact + membership verification.** Local/durable parity, upload absence, registry
   absence and vector absence are checked.
7. **Database DELETE.** Only now is the ownership row removed.
8. **Post-DB verification.** Registry and vector absence are checked again.

### Compensation

Compensation (restoring the exact pre-deletion artifact state and verifying it by
read-back) is possible **only before the first DB deletion attempt**. Once the DB DELETE
has started, artifacts are never restored, because the DELETE may already have committed
and restoring would resurrect deleted text. If compensation cannot be verified, or the DB
outcome is ambiguous, the scope is marked **BROKEN** and the API returns
`503 SCOPE_INCONSISTENT`.

### DB confirmation and ambiguous outcomes

The DB DELETE runs in a shielded task so request cancellation cannot cancel it. If it
raises, returns no row, or the request is cancelled, the row is re-read with
`SELECT ... FOR UPDATE` under `lock_timeout`/`statement_timeout`:

- row provably absent -> the deletion is treated as committed;
- row still present, confirmation error or timeout -> **BROKEN** (the final state is unknown).

The owner predicate uses `user_id IS NULL` for a NULL owner, never `= NULL`.

### Worker tracking and cancellation

`app/services/workers.py` keeps a per-event-loop registry of executor-thread workers and
background jobs with their session/document IDs. Every `asyncio.to_thread` call site is
tracked. The registry retains the real `concurrent.futures` completion signal, so a record
is removed only when the thread has genuinely finished. Cancelling the awaiting coroutine
does **not** stop the thread; the deletion waits for real completion (safe under repeated
cancellation) before compensating or releasing its barrier. A thread can never be forcibly
stopped, and the code never claims that it was.

### Shutdown draining

On shutdown the registry stops accepting new tracked work (`503 SERVER_SHUTTING_DOWN`
where a request can still start it) and drains running workers for at most
`WORKER_SHUTDOWN_TIMEOUT_SECONDS` (default 30). On timeout it keeps all active records and
stays non-accepting, logs the active workers, and the application raises instead of
silently abandoning them. State resets only on the next application startup.

**Timeout relationship (three levels):** Render waits `maxShutdownDelaySeconds` after SIGTERM
(default 30, maximum 300; `render.yaml` sets **60**), Gunicorn uses `--graceful-timeout`
(**45**), and the application drains tracked workers for `WORKER_SHUTDOWN_TIMEOUT_SECONDS`
(**30**). The required chain is:

```text
Render 60  >  Gunicorn 45  >  app drain 30
```

Keep a margin of at least 10 seconds between levels. Render’s shutdown delay cannot be
customized for a service with a persistent disk; this service has none. If a worker outlives
the drain and the platform window, the platform kills the process: in-flight work is
abandoned, not completed. The separate Gunicorn worker timeout remains 120 seconds.
`DELETE_DB_CONFIRM_TIMEOUT_SECONDS` must stay below `DELETE_BARRIER_TIMEOUT_SECONDS`.

### BROKEN scope

A BROKEN scope rejects new activity leases and new deletions with
`503 SCOPE_INCONSISTENT` (upload, chat, list/get, delete, background processing). It is
**process-local and in-memory**: there is no API to repair it, it is not shared between
workers, and it disappears on restart. After a restart the scope is usable again, but
inconsistent artifacts are not repaired automatically; a document left in
`processing` is marked failed by the stale-processing expiry after
`PROCESSING_TIMEOUT_MINUTES`.

### Known limitations before multi-worker or production deployment

- `ScopeGate`, the worker registry and the rate limiters are per process. Multiple workers
  would need shared coordination (for example PostgreSQL advisory locks) and a shared
  BROKEN state.
- BROKEN is not persisted and there is no repair/verification tool after a restart.
- A crash during the DB call is not repaired; there is no durable deletion journal.
- Object-store verification covers only the known key universe (the R2 client has no LIST).
- Python threads cannot be cancelled; shutdown can only wait, bound, and report.
- The Render disk is an ephemeral **cache**. With `STORAGE_BACKEND=r2` configured correctly, durable artifacts live in the configured object store (Filebase in production) and are not lost when the disk is recycled; only in local storage mode can artifacts be lost independently of the DB.

## Build-time and startup validation

These are deliberate fail-safes, not suggestions:

- **Vercel build:** fails if `RENDER_BACKEND_URL` is missing/invalid or if
  `VITE_API_BASE_URL` is missing or not exactly `/api`. A local `npm run build` does not need
  either value and still succeeds.
- **Render startup (`APP_ENV=production`):** refuses to start if a required secret is missing or
  still a placeholder, if `ALLOWED_ORIGINS` is missing/`*`/not HTTPS, if the database URL lacks
  `sslmode=require`/`sslmode=verify-full`, if SMTP is selected without `SMTP_USE_TLS=true`, if
  the email provider is incomplete, or if storage is not writable. Every problem is listed in
  one log message. Remote database connections are always opened with effective
  `sslmode=verify-full`.
- **Migrations:** not run by the Render build or start command. The approved
  `scripts/migrate.py --apply` step uses `DATABASE_URL_DIRECT`; a missing, placeholder, pooled or
  non-TLS URL is refused (exit 2).
- **Startup warnings:** *when `STORAGE_BACKEND=local`*, a temporary-storage warning; also
  non-proxy-safe upload limits, a missing direct Neon URL used for migrations, and
  `REFRESH_COOKIE_PATH=/auth` behind the `/api` proxy. A multi-worker environment
  (`WEB_CONCURRENCY`, `GUNICORN_WORKERS`, `UVICORN_WORKERS`, `GUNICORN_CMD_ARGS`) is also
  flagged: locks, gates, rate limiters and the worker registry are process-local and this build
  is supported only with one worker. Warnings are logged without stopping the server, and the
  storage warning does not apply when object storage (`r2`) is active.
- **Readiness probes:** `/ready` is public (Render's health check has no credentials). Its
  read-only database/schema result is cached and single-flighted for `READY_CACHE_SECONDS`
  (default 5) so repeated probes cannot amplify database load. `/health` remains liveness-only
  and does not touch the database. Separately, `GET /ready/storage` reports object-storage
  availability **only when `STORAGE_HEALTHCHECK_ENABLED=true`** (disabled by default): one
  bounded, cached, single-flighted GET of a fixed non-existent key (404 = reachable), never
  a PUT/DELETE/HEAD/LIST. It does not change `/ready` semantics or the Render health check.
  The retention report (`backend/scripts/purge_expired_auth.py`) and orphan report
  (`backend/scripts/reconcile_orphans.py`) are **report-only** in this codebase: owner-selected proposed
  30-day retention windows (selected proposal only; no purge is authorized or implemented), and neither tool deletes data —
  any future execution requires explicit owner approval and live verification first.

## Staged deployment runbook

Each step marks whether it is local-only or needs external credentials/approval.

1. **Prepare and verify Neon.** [External credentials] Create the project/branch, copy the
   pooled and direct URLs with `sslmode=require`. Before the first migration run the local
   checks: `pytest tests/test_migration_dsn.py tests/test_migrations_lock.py`.
2. **Prepare a private Filebase bucket and credentials.** [External credentials] Create the
   bucket, keep it private, and create an access key scoped to it (for the Cloudflare R2
   alternative, an R2 token). Locally verify the code with
   `pytest tests/test_storage.py tests/test_deletion_verification.py`.
3. **Verify Gemini model and embedding configuration.** [External credentials] Confirm the
   configured text model exists and that the embedding model returns `EMBEDDING_DIMENSIONS`
   values. Locally: `pytest tests/test_embeddings.py tests/test_generation.py`.
4. **Verify the Resend sender/domain.** [External credentials] Confirm the domain is verified
   and `EMAIL_FROM` matches it. Locally: `pytest tests/test_email_delivery.py`.
5. **Configure Render environment variables.** [External] Set every `sync: false` value,
   `REFRESH_COOKIE_PATH=/api/auth`, `ALLOWED_ORIGINS=https://<vercel-domain>`, Filebase/object-storage and Neon values.
   Locally check the docs and startup validation:
   `pytest tests/test_production.py tests/test_deployment_readiness.py`.
6. **Run migrations only after a separate, explicit approval.** [Approval + Neon access]
   `python scripts/migrate.py` (status), then `--apply`, then status again. The plan must
   list all four migrations in order — `001_auth.sql`, `002_documents.sql`,
   `003_mfa.sql`, `004_mfa_recovery_codes.sql` (all four must be included in the
   release; see “Database migrations”). Never use the pooled URL.
7. **Deploy Render and verify health.** [Approval] Wait for the deploy and check
   `https://<render-service-host>/health` and `/ready`.
8. **Configure Vercel `RENDER_BACKEND_URL`.** [External] Set it to the Render HTTPS origin and
   keep `VITE_API_BASE_URL=/api`. Confirm in the dashboard that the Root Directory is
   `frontend` and no command overrides diverge from the pins in `vercel.ts` /
   `vercel.config.mjs` (dashboard verification itself is a live-only step).
9. **Redeploy Vercel.** [External] A configuration or environment change requires a new build.
10. **Run production HTTPS smoke tests.** [External] Follow “Post-deploy smoke tests” below.

## Post-deploy smoke tests

These are **live** checks: they require the deployment, credentials and external services.
They have not been run in this repository.

- [ ] `GET https://<render-service-host>/health` returns 200.
- [ ] `GET https://<render-service-host>/ready` returns 200 (database + schema).
- [ ] `GET https://<vercel-domain>/api/health` returns the same health JSON.
- [ ] Signup returns `email_sent: true`, or `false` with an honest blocker code.
- [ ] Verification email arrives; the verification link opens the Vercel page.
- [ ] Login works; **reload the page** and remain logged in (refresh cookie path test).
- [ ] Logout succeeds; a reload stays logged out and the refresh cookie is gone or expired.
- [ ] Password reset: the email arrives, the reset succeeds, the old password fails and existing sessions are rejected.
- [ ] Upload a small PDF **and** a DOCX; processing reaches **Ready**.
- [ ] Ask a grounded question; the answer cites the uploaded document (PDF page / DOCX paragraph section).
- [ ] An out-of-scope question returns exactly:
      `I couldn't find this information in your uploaded documents.`
- [ ] Two accounts: A cannot list, get, delete or chat against B's document; B's document is never cited to A.
- [ ] Delete removes the document and later answers no longer cite it.
- [ ] Restart Render; the document list and chat still work from Filebase, and the account/session works after re-login.
- [ ] Test 4 MB, 8 MB, and 10 MB uploads; lower `MAX_FILE_SIZE_MB` if needed.
- [ ] Render logs show `STORAGE_BACKEND=r2` behavior (no temporary-storage warning), and the Filebase bucket is not publicly readable.
- [ ] HTTPS only; `__Secure-documind_refresh` shows `Secure; HttpOnly; SameSite=Lax; Path=/api/auth`
      and `__Host-documind_csrf` shows `Secure; Path=/` with no `Domain`.
- [ ] Verification/reset emails use `#token=...`; the address bar shows no token after the page
      loads, and a legacy `?token=...` link still works during the transition (until the
      proposed, unratified 2027-06-30 sunset — see README).
- [ ] Browser devtools/network/localStorage show no API keys or access/refresh tokens (only the non-secret session ID may be stored).

## Recruiter demo checklist

- [ ] Open the backend `/health` URL about a minute before the demo so Render wakes from idle.
- [ ] Sign in and upload the documents you will discuss shortly before presenting.
- [ ] Confirm the document list shows them and a test question returns a cited answer.
- [ ] Keep the demo short; Render Free sleeps after ~15 minutes idle and its disk is disposable.
- [ ] After a restart, refresh the page and confirm the documents return from Filebase.
- [ ] You can promise document persistence with Filebase, but say that the local cache is rebuilt and the bucket must stay private.

## Rollback

**Application code rollback is not a database restore.** Redeploying old code changes only which
code runs; it does not revert schema changes or bring back deleted rows.

1. **Frontend:** redeploy the previous Vercel deployment.
2. **Backend:** redeploy the previous Render deploy. Do not run destructive down-migrations.
3. **Database (schema/data):** migrations are additive, so the normal rollback is to deploy the
   previous compatible app version and keep the newer schema. If a migration or data change is
   actually wrong, restore the Neon backup/restore point recorded before the first production
   migration (see “Before the first production migration”). That discards everything written
   after the restore point. Fix a bad schema change with a new forward migration.
4. **Storage:** with `STORAGE_BACKEND=r2`, uploaded objects persist independently of Render
   restarts. A code rollback does not delete or restore object-storage objects; do not delete them as part of
   an application rollback. The local `STORAGE_DIR` cache may be discarded safely.

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Logged out on reload or after ~15 minutes | Refresh cookie path does not match the `/api` prefix | Set `REFRESH_COOKIE_PATH=/api/auth` and redeploy Render. |
| CORS error | `ALLOWED_ORIGINS` is missing, has a path/trailing slash, or uses `http://` | Use the exact `https://<vercel-domain>` origin. |
| `502`/`503`/`504` on first request | Render cold start or Neon suspended | Wait for the wake banner to finish; retry. |
| `/api/health` returns 404 | `RENDER_BACKEND_URL` points at the wrong host, or the Vercel project is serving an old deployment | Fix `RENDER_BACKEND_URL`, redeploy Vercel, and confirm the build log shows the `/api/*` rewrite. |
| Vercel build fails with `RENDER_BACKEND_URL is required` | The variable is missing for Production/Preview | Add `RENDER_BACKEND_URL=https://<render-service-host>` and redeploy. |
| Vercel build fails with `VITE_API_BASE_URL must be exactly /api` | The frontend was pointed at a full backend URL or a path other than `/api` | Set `VITE_API_BASE_URL=/api` and redeploy; keep the browser same-origin. |
| Signup succeeds but no email | Resend domain unverified, sender mismatch, or quota exhausted | Verify the domain, match `EMAIL_FROM`, check quota. |
| Email provider rejects SMTP | Render Free blocks ports 25/465/587 | Use Resend HTTPS or an allowed port such as 2525. |
| `413` on upload | Proxy/body limit | Lower `MAX_FILE_SIZE_MB` or `MAX_FILES_PER_UPLOAD`. |
| `ROUTER_EXTERNAL_TARGET_ERROR` | Vercel 120 s proxy timeout | Lower upload size or Gemini timeouts. |
| Production refuses to start | Missing/placeholder env vars, bad `ALLOWED_ORIGINS`, or storage not writable | Read the Render log; it lists every problem. |
| Approved migration step fails | `DATABASE_URL_DIRECT` missing, blank, placeholder, pooled (`-pooler`), or missing `sslmode=require` | Set `DATABASE_URL_DIRECT` to the direct (non-pooler) Neon URL. Never use the pooled URL for migrations. |
| Unexpected `429` | Per-client / per-email / global auth limits | Normal for a demo; wait, or raise the limits deliberately. Check which bucket was hit. |

## Security notes

- `.env` files are ignored and must never be committed. `.env.example` contains placeholders only.
- Keep `JWT_SECRET`, `INDEX_SIGNING_KEY`, `GOOGLE_API_KEY`, `RESEND_API_KEY`, and database URLs
  only in the Render/Vercel dashboards or local untracked `.env` files.
- Rotate a secret immediately if it is ever exposed in a commit, log, screenshot, or chat.
- The frontend must never contain backend secrets; only `VITE_*` values are exposed to the browser.
  `RENDER_BACKEND_URL` is read only by `frontend/vercel.ts` at build time and is not shipped.
- Filebase (through the S3-compatible `r2` backend; Cloudflare R2 is the alternative) is
  used for persistent artifacts; the bucket must remain private and its credentials server-side only.

### Auth, session and retrieval guarantees to preserve

- **Signup stays neutral.** The endpoint always returns the same `201` body and sets no
  session/auth cookie, including for an existing address or a failed email hand-off. Never add
  a `verification_token` (or session) to that public response.
- **Verification and reset are atomic.** Token consumption, the account-state write, and (for
  reset) revocation of every session run in one repository transaction. The tokens are
  single-use and expire via `EMAIL_TOKEN_TTL_HOURS` / `PASSWORD_RESET_TTL_MINUTES`.
- **Email links use fragments.** Verification and reset links point at `#token=...`; the SPA
  strips the fragment before making a request. Legacy `?token=...` links are accepted only
  during the transition, and the backend never generates them.
- **Cookies in production.** `__Secure-documind_refresh` (HttpOnly, `Secure`, no `Domain`,
  Path=`REFRESH_COOKIE_PATH`) and `__Host-documind_csrf` (`Secure`, Path=`/`, no `Domain`).
  Development keeps the unprefixed names over plain HTTP. If a prefixed and a legacy cookie
  both arrive, the prefixed one wins; logout/account deletion clear both names. Keep
  `REFRESH_COOKIE_PATH=/api/auth` behind the Vercel `/api` rewrite.
- **Multi-session ownership is fail-closed.** A signed-in caller searches only documents owned
  by their account, across that account's login sessions. Unknown or unowned document IDs
  return `404`. If any owned session's registry/index is missing, corrupt, unloadable or
  dimension-mismatched, `/chat` returns `503 SEARCH_UNAVAILABLE` without calling Gemini.
- **RAG guardrails are best-effort.** Retrieved text is marker-wrapped, and replies that echo a
  marker, leak instruction text, or cite an unretrieved filename/UUID/page/paragraph are
  rejected with `AI_OUTPUT_BLOCKED` / `AI_CITATION_INVALID`. This does not prove semantic
  grounding and does not make prompt injection impossible.
- **Migrations are allow-listed.** Only `CREATE TABLE` and `CREATE [UNIQUE] INDEX` statements
  are accepted. An unsafe, malformed or empty migration rejects the entire plan, and the
  migration CLI validates the plan before opening a database connection.
- **One process only.** Session lock stripes, the bounded `ScopeGate` registry, worker tracking
  and the rate limiters are process-local. Running multiple workers would multiply limits and
  break cross-process deletion/ownership assumptions; keep `--workers 1` and the documented
  Render/Gunicorn settings.
- **Local tests use no live services.** Backend `pytest` uses in-memory repositories and fakes;
  Playwright uses a temporary `STORAGE_DIR`, a local fake Gemini server, and a test-only token
  capture in `backend/tests/e2e_server.py`. Tests requiring PostgreSQL, R2, Gemini or Resend
  credentials are skipped or opt-in, so a green local run is not live-integration proof.
