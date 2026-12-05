# DocuMind Free-Tier Deployment Guide

> This guide targets the approved **free** stack. No deployment was performed while writing it.
> Replace every `<...>` placeholder with the value from your own dashboard. Never commit real
> secrets, and never paste credentials into chat, tickets, logs, or documentation.

## Target stack (no paid services)

| Layer | Service | Free-tier notes |
|---|---|---|
| Backend | Render Free web service | Sleeps after ~15 minutes idle; cold start can take about a minute. |
| Frontend | Vercel Free | Static Vite build; `frontend/vercel.mjs` generates the `/api/*` rewrite from `RENDER_BACKEND_URL`. |
| Database | Neon Free PostgreSQL | Autosuspends when idle; accounts and sessions survive Render restarts. |
| Email | Resend Free (or SMTP on an allowed port) | Free quota is limited; a verified domain is required for arbitrary recipients. |
| AI | Gemini free quota | Embeddings and chat generation; no key in the frontend. |
| Storage | Render Free temporary local disk | `STORAGE_BACKEND=local`, `STORAGE_DIR=/tmp/documind`. No R2, no persistent disk. |

## What survives and what does not

- **Survives:** accounts, sessions, refresh tokens, email tokens, document ownership rows in Neon.
- **Lost on restart, redeploy, crash, or idle spin-down:** uploaded files, extracted text, chunks,
  FAISS indexes, and the document list stored on the Render local disk.
- **Orphaned metadata:** Neon keeps the `documents` rows, so a restart can leave rows whose
  uploaded file, chunks, and index no longer exist. The API hides them (the list is empty) and
  chat reports `NO_DOCUMENTS`; the rows are not automatically deleted.
- The app logs a startup warning describing this temporary-storage behaviour. The UI tells users
  that documents may need re-uploading after a restart.

This is the accepted demo configuration. A paid persistent disk or R2 is a future upgrade, not a
deployment requirement.

## Render environment variables

Set these in the Render dashboard (or let the Blueprint create the non-secret ones). Never commit
real values.

| Name | Required | Example placeholder | Purpose |
|---|---:|---|---|
| `APP_ENV` | yes | `production` | Enables production startup checks, secure cookies, JSON logs, hides `/docs`. |
| `PYTHON_VERSION` | yes | `3.11.11` | Render requires a full `x.y.z` version. |
| `LOG_LEVEL` | no | `INFO` | Log verbosity. |
| `STORAGE_BACKEND` | yes | `local` | Approved free-tier storage. |
| `STORAGE_DIR` | yes | `/tmp/documind` | Writable but disposable on Render Free. |
| `REFRESH_COOKIE_PATH` | yes | `/api/auth` | Must match the Vercel `/api` prefix or refresh/logout cookies will not be sent. |
| `DATABASE_URL` | yes | `postgresql://USER:PASSWORD@<neon-pooled-host>/DB?sslmode=require` | Pooled Neon URL used by the running app. |
| `DATABASE_URL_DIRECT` | yes | `postgresql://USER:PASSWORD@<neon-direct-host>/DB?sslmode=require` | Direct (non-pooler) Neon URL used by migrations. Required: the session advisory lock is only safe on a direct connection. |
| `JWT_SECRET` | yes | `REPLACE_WITH_32_PLUS_RANDOM_CHARACTERS` | HS256 access-token signing; at least 32 characters. |
| `INDEX_SIGNING_KEY` | yes | `REPLACE_WITH_32_PLUS_RANDOM_CHARACTERS` | Signs local index artifacts; at least 32 characters. |
| `GOOGLE_API_KEY` | yes | `REPLACE_WITH_GEMINI_KEY` | Gemini embeddings and chat. `GEMINI_API_KEY` is accepted as an alias. |
| `ALLOWED_ORIGINS` | yes | `https://<vercel-domain>` | Exact Vercel origin. No path, no trailing slash, no `*`. |
| `EMAIL_PROVIDER` | yes | `resend` | `resend` or `smtp`; `console` is forbidden in production. |
| `RESEND_API_KEY` | when Resend | `REPLACE_WITH_RESEND_KEY` | Resend HTTPS delivery. |
| `EMAIL_FROM` | yes | `DocuMind <noreply@your-verified-domain>` | Must match a verified Resend domain. |
| `EMAIL_VERIFICATION_BASE_URL` | yes | `https://<vercel-domain>/verify-email` | Must be HTTPS in production. |
| `PASSWORD_RESET_BASE_URL` | yes | `https://<vercel-domain>/reset-password` | Must be HTTPS in production. |

The Blueprint also sets these non-secret values, so you do not type them by hand:
`MAX_FILE_SIZE_MB=4`, `MAX_FILES_PER_UPLOAD=1`, `AUTH_GLOBAL_RATE_LIMIT_PER_MINUTE=300`,
`FORWARDED_ALLOW_IPS=127.0.0.1`. Leave them as committed unless you deliberately re-test the proxy
upload path; the backend remains authoritative over the frontend defaults. `APP_VERSION` keeps its
built-in default and does not need to be set.

### Which values are secret?

- **Secret — dashboard only, never Git:** `DATABASE_URL`, `DATABASE_URL_DIRECT`, `JWT_SECRET`,
  `INDEX_SIGNING_KEY`, `GOOGLE_API_KEY`, `RESEND_API_KEY`, `SMTP_PASSWORD`.
- **Public configuration — safe in the Blueprint/source:** `APP_ENV`, `PYTHON_VERSION`, `LOG_LEVEL`,
  `STORAGE_BACKEND`, `STORAGE_DIR`, `REFRESH_COOKIE_PATH`, the `MAX_*`/`AUTH_*` limits and
  `FORWARDED_ALLOW_IPS`.
- **Environment-specific, not secret:** `ALLOWED_ORIGINS`, `EMAIL_PROVIDER`, `EMAIL_FROM`,
  `EMAIL_VERIFICATION_BASE_URL`, `PASSWORD_RESET_BASE_URL`. They contain your deployed domain;
  keep them in the dashboard so a fork cannot point production at someone else's site.
- **Sources:** Neon Console → pooled/direct connection strings; Google AI Studio → `GOOGLE_API_KEY`;
  Resend dashboard → `RESEND_API_KEY` and a verified sender; a password manager or
  `python -c "import secrets; print(secrets.token_hex(32))"` → `JWT_SECRET`/`INDEX_SIGNING_KEY`;
  the Vercel project domain → `ALLOWED_ORIGINS` and the email base URLs.

Optional SMTP mode (`EMAIL_PROVIDER=smtp`): `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`,
`SMTP_PASSWORD`, `SMTP_FROM`, `SMTP_USE_TLS`. These are not in the Blueprint; add them in the
dashboard. Render Free blocks outbound ports **25, 465, and 587**, so a standard SMTP provider on
587 will not work. Use an HTTPS API such as Resend, or a provider that supports port **2525**.

Never set `EMAIL_PROVIDER=console` or `DEV_PRINT_EMAIL_TOKENS=true` in production.

## Vercel environment variables

| Name | Required | Value | Purpose |
|---|---:|---|---|
| `VITE_API_BASE_URL` | yes | `/api` | Baked into the browser bundle: same-origin API prefix served by the Vercel rewrite. |
| `RENDER_BACKEND_URL` | yes | `https://<render-service-host>` | Read at build time by `frontend/vercel.mjs` to generate the `/api/*` rewrite. Not exposed to the browser. |
| `NODE_VERSION` | optional | e.g. `22` | Only if Vercel's default Node is too old; the project requires `^20.19.0 || >=22.12.0`. |

`VITE_API_BASE_URL` and `RENDER_BACKEND_URL` are used at **build time**. Changing either
requires a new Vercel deployment.

- `VITE_API_BASE_URL` must be exactly `/api` (a trailing slash is normalized). A Vercel build
  **fails early** if it is missing or is a full backend URL, because the browser bundle would
  either have no API address or would break the same-origin cookie flow.
- `RENDER_BACKEND_URL` must be the Render **origin** only, with `https://` and no path. A Vercel
  build **fails early** if it is missing, not HTTPS, or still contains a placeholder. This
  replaces the old static Vercel config placeholder-editing step; do not add a static
  `vercel.json` next to it (Vercel allows only one configuration file per project).

The rewrite keeps browser requests same-origin under `/api`, so the `HttpOnly` refresh cookie
stays first-party. The backend must use `REFRESH_COOKIE_PATH=/api/auth`.

## Neon setup

1. Create a Neon project in a region close to Render.
2. Create or choose a **dedicated deployment branch** (see the branch recommendation below).
3. Open **Connect** and copy two connection strings:
   - **Pooled** URL (host contains `-pooler`) → Render `DATABASE_URL`.
   - **Direct** URL (no `-pooler`) → Render `DATABASE_URL_DIRECT`.
4. Both URLs must include `sslmode=require`. Neon's default `channel_binding=require` is fine.
5. Never paste the URLs into a commit, document, chat, or log.

### Pooled versus direct

- **Pooled** (`-pooler`): PgBouncer in transaction mode. Best for the running app because it
  multiplexes many short-lived connections. The app uses a small async pool per repository.
- **Direct** (no `-pooler`): a normal PostgreSQL session. **Required** for migrations:
  the session-level advisory lock is only guaranteed on a direct connection.
- `DATABASE_URL_DIRECT` must always be the direct URL. Never point it at the pooled host,
  even if the direct host is temporarily unreachable: production startup fails without it.
  The Render build command runs `python scripts/migrate.py --apply`, so the direct Neon host
  must be reachable from the Render build environment. If it is not, the build fails; running
  the migration once from another machine does not make the Render build succeed. In that
  case, make the direct host reachable from Render or adjust the build command (for example,
  run migrations from a step that can reach Neon). The app also runs migrations lazily on
  first database-pool creation.

### Branch recommendation

No non-secret project metadata in this repository identifies a previously prepared Neon project or
branch. The only place a branch could be encoded is the connection string in `backend/.env`, which
this review did not read.

- If you already have a **dedicated deployment branch** (for example `production`), reuse it.
- Otherwise create a **new deployment branch** (for example `production`) from the current `main`
  branch. Do not point production at a branch used for local tests or experiments.
- Keep local/test branches separate so test rows and schema experiments never reach the deployed
  app.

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
3. Build command:
   `pip install -r requirements.txt -c constraints.txt && python scripts/migrate.py --apply`
4. Start command:
   `gunicorn app.main:app -k uvicorn.workers.UvicornWorker --bind 0.0.0.0:$PORT --workers 1 --timeout 120`
5. Health check: `/ready`. Liveness is also available at `/health`.
6. Set every `sync: false` secret in the dashboard **before** the first deploy.
7. Watch the build log for the migration step. A failed migration fails the build.
8. Confirm `/ready` returns 200. If Neon is suspended, the first check may be slow; retry.

Dependency installs are reproducible: `backend/constraints.txt` pins the important transitive
packages (compiled wheels and the auth/HTTP stack) to the versions tested on Python 3.11. Update
a pin only together with a full test run. `backend/requirements-dev.txt` adds `pytest` for local
development and is never used by the Render build.

Render Free limitations:

- 0.1 CPU, 512 MB RAM, one instance, 750 instance hours/month.
- No shell or one-off jobs on the free plan.
- Ephemeral filesystem; `/tmp/documind` is writable but disposable.
- Sleeps after ~15 minutes idle; cold starts can take about a minute.
- Outbound SMTP ports 25/465/587 are blocked.

## Vercel deployment

1. Create a Vercel project with **Root Directory** `frontend`.
2. Framework preset: Vite. Build command: `npm run build`. Output directory: `dist`.
3. Set `VITE_API_BASE_URL=/api` for Production (and Preview if you test preview URLs).
4. Set `RENDER_BACKEND_URL=https://<render-service-host>` for Production (and Preview).
   Use the Render origin only, for example `https://documind-api-abc1.onrender.com`.
   `frontend/vercel.mjs` reads it and generates the `/api/*` rewrite at build time.
5. Deploy. If `RENDER_BACKEND_URL` is missing/invalid or `VITE_API_BASE_URL` is not `/api`,
   the build fails with a clear message instead of publishing a broken site.
6. Test `https://<vercel-domain>/api/health`. It must return the backend health JSON.
7. The SPA fallback (`/(.*)` -> `/index.html`) is generated after the `/api` rewrite; keep that
   order when changing `vercel.mjs`.
8. If you use Preview deployments, add each preview origin to `ALLOWED_ORIGINS` and set both
   Vercel variables for the Preview environment, or auth will fail there.

There must be **one** Vercel configuration file. `frontend/vercel.mjs` is the source of truth;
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

- Files: `backend/migrations/001_auth.sql` and `backend/migrations/002_documents.sql`.
- They are additive and idempotent: `CREATE TABLE IF NOT EXISTS`, `CREATE INDEX IF NOT EXISTS`,
  and a `schema_migrations` ledger. Destructive statements are refused before execution.
- Migrations run in two places:
  1. The Render build command (`python scripts/migrate.py --apply`).
  2. Lazily on the first database-pool creation by the auth and document repositories.
- `scripts/migrate.py` uses **only** `DATABASE_URL_DIRECT`; it never falls back to the pooled
  `DATABASE_URL`. The URL is validated before any connection: missing, blank, placeholder,
  non-TLS, or a `-pooler` hostname returns exit code 2 and fails the Render build.
- The auth and document repositories use the same direct DSN for their lazy first-run
  migrations; ordinary application queries keep using the pooled `DATABASE_URL`.
- Runners serialize on a PostgreSQL **session** advisory lock (`MIGRATION_LOCK_KEY` in
  `backend/app/migrations.py`), so two builds cannot apply migrations concurrently. Session
  advisory locks require the direct endpoint; Neon's transaction-pooled PgBouncer endpoint
  does not guarantee them.
- Do not write destructive down-migrations. Fix a bad migration with a new forward migration.

### Before the first production migration (mandatory)

Create a restorable point **before** the first build runs `python scripts/migrate.py --apply`:

1. In the Neon Console, create a **backup / restore point** (or a dedicated snapshot or branch)
   for the deployment branch. Use the feature available on your Neon plan. This guide does not
   create, reset, or modify any Neon branch for you.
2. Record the restore point's name or ID, its timestamp, and the branch it covers in your private
   deployment notes. Do not commit project identifiers you consider sensitive.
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

- Auth requests are limited three ways: per client, per email/token, and one shared global
  ceiling (`AUTH_GLOBAL_RATE_LIMIT_PER_MINUTE`, default `300`).
- The per-client bucket uses a valid `X-Session-ID` when present and falls back to the direct
  peer IP. This avoids putting every user behind the Vercel -> Render proxy into one tiny
  bucket. Forwarded headers are never read by the application.
- `render.yaml` sets `FORWARDED_ALLOW_IPS=127.0.0.1` instead of Render's Python default of
  `*`. This is deliberately conservative:
  - If Render's proxy connects from loopback, Uvicorn extracts the rightmost untrusted
    `X-Forwarded-For` entry (spoof-resistant).
  - If Render's proxy connects from a non-loopback address, Uvicorn ignores forwarded headers
    entirely and `request.client.host` stays the proxy address. This is still spoof-resistant,
    but the real client IP may not be available.
  - Render does not document the proxy's source address, so the exact case cannot be verified
    from this repository. The app does not depend on the real IP for authorization.
- Refresh and logout do not use an email bucket: they carry no email address, and a shared
  constant key would throttle all users together.
- Limiters are in-memory and per process. `--workers 1` keeps the ceilings exact; scaling to
  more workers multiplies them. A restart resets the counters.

## Build-time and startup validation

These are deliberate fail-safes, not suggestions:

- **Vercel build:** fails if `RENDER_BACKEND_URL` is missing/invalid or if
  `VITE_API_BASE_URL` is missing or not exactly `/api`. A local `npm run build` does not need
  either value and still succeeds.
- **Render startup (`APP_ENV=production`):** refuses to start if a required secret is missing or
  still a placeholder, if `ALLOWED_ORIGINS` is missing/`*`/not HTTPS, if the database URL lacks
  `sslmode=require`, if the email provider is incomplete, or if storage is not writable. Every
  problem is listed in one log message.
- **Render build:** runs `python scripts/migrate.py --apply`. A missing/placeholder database URL
  or a remote URL without `sslmode=require` fails the build; migrations are additive and recorded
  in `schema_migrations`.
- **Startup warnings:** temporary local storage, non-proxy-safe upload limits, a missing direct
  Neon URL used for migrations, and `REFRESH_COOKIE_PATH=/auth` behind the `/api` proxy are logged
  as warnings without stopping the server.

## Ordered deployment checklist

1. Create the Neon project and deployment branch; copy pooled and direct URLs with
   `sslmode=require`.
2. Verify the Resend domain and sender, or choose an allowed SMTP/HTTPS provider.
3. Reuse your existing `JWT_SECRET` and `INDEX_SIGNING_KEY` if they are at least 32 characters and
   not a `REPLACE_` placeholder; otherwise generate new ones. Obtain a Gemini API key.
4. Create the Render Blueprint/service; set every secret and `REFRESH_COOKIE_PATH=/api/auth`.
5. Deploy Render; watch the migration step; wait for `/ready`.
6. Test `https://<render-service-host>/health` and `/ready` directly.
7. Create the Vercel project with `VITE_API_BASE_URL=/api` and
   `RENDER_BACKEND_URL=https://<render-service-host>`; deploy. Do not create `vercel.json`.
8. Test `https://<vercel-domain>/api/health`.
9. Set `ALLOWED_ORIGINS` to the exact Vercel origin and the email base URLs to the Vercel pages;
   redeploy Render.
10. Run the smoke tests below.

## Post-deploy smoke tests

- [ ] `GET https://<render-service-host>/health` returns 200.
- [ ] `GET https://<render-service-host>/ready` returns 200.
- [ ] `GET https://<vercel-domain>/api/health` returns the same health JSON.
- [ ] Signup returns `email_sent: true`, or `false` with an honest blocker code.
- [ ] Verification email arrives; verification link opens the Vercel page.
- [ ] Login works; **reload the page** and remain logged in (refresh cookie path test).
- [ ] Upload a small PDF/DOCX; processing reaches **Ready**.
- [ ] Ask a grounded question; answer cites the uploaded document.
- [ ] An out-of-scope question returns exactly:
      `I couldn't find this information in your uploaded documents.`
- [ ] User A cannot access user B's document IDs (404).
- [ ] Delete removes the document and later answers no longer cite it.
- [ ] Restart Render; documents are gone, but the account/session still works after re-login.
- [ ] Test 4 MB, 8 MB, and 10 MB uploads; lower `MAX_FILE_SIZE_MB` if needed.
- [ ] Render logs show the temporary-storage warning.
- [ ] Browser devtools/network show no API keys or secrets.

## Recruiter demo checklist

- [ ] Open the backend `/health` URL about a minute before the demo so Render wakes from idle.
- [ ] Sign in and upload the documents you will discuss shortly before presenting.
- [ ] Confirm the document list shows them and a test question returns a cited answer.
- [ ] Keep the demo short; Render Free sleeps after ~15 minutes idle and its disk is disposable.
- [ ] If the page is used after a restart, re-upload the documents and explain why.
- [ ] Do not promise persistent document storage: accounts and sessions persist, documents may not.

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
4. **Storage:** there is no persistent disk. Documents uploaded before a restart are already gone;
   users must re-upload. Do not claim otherwise in the UI.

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
| Build fails at migration | `DATABASE_URL_DIRECT` missing, blank, placeholder, pooled (`-pooler`), or missing `sslmode=require` | Set `DATABASE_URL_DIRECT` to the direct (non-pooler) Neon URL. Never use the pooled URL for migrations. |
| Unexpected `429` | Per-client / per-email / global auth limits | Normal for a demo; wait, or raise the limits deliberately. Check which bucket was hit. |

## Security notes

- `.env` files are ignored and must never be committed. `.env.example` contains placeholders only.
- Keep `JWT_SECRET`, `INDEX_SIGNING_KEY`, `GOOGLE_API_KEY`, `RESEND_API_KEY`, and database URLs
  only in the Render/Vercel dashboards or local untracked `.env` files.
- Rotate a secret immediately if it is ever exposed in a commit, log, screenshot, or chat.
- The frontend must never contain backend secrets; only `VITE_*` values are exposed to the browser.
  `RENDER_BACKEND_URL` is read only by `frontend/vercel.mjs` at build time and is not shipped.
- No R2, paid storage, or persistent disk is required for this deployment.
