# DocuMind: Deployment Guide (Phase 5)

This guide puts DocuMind on the internet: the **backend** (FastAPI + FAISS) on **Render** and the
**frontend** (React) on **Vercel**. It is written for a first deployment. Follow it in order.

> **Dashboards change.** Button names and screens on Render, Vercel and Google may differ a little
> from what is written here. The *values* (commands, paths, variable names) are the important part.
> Free-tier limits change too: **always confirm them on the provider's pricing page** before you
> rely on them (Render: https://render.com/pricing, Vercel: https://vercel.com/pricing).

**Verification status (honest summary).** Nothing in this guide has been run against a real Render or Vercel
account by the author, so **live deployment is NOT VERIFIED** until you do it and tick the checklist in
section 7. What *was* checked: the commands and field names against the code; the Render facts below against
Render's documentation on 2026-11-29 (free web services sleep after 15 minutes without traffic and need
about one minute to wake; the free filesystem is ephemeral; persistent disks are not available on Free;
`.python-version` must be in the **root of the repo** and `PYTHON_VERSION` wins if both are set). Expect to
read the logs once or twice.

### The whole plan in 8 steps (details in the sections below)
1. Generate your own `INDEX_SIGNING_KEY` and get a Gemini key (sections 1.1 and 2).
2. Put the project on GitHub (section 4.1). Never commit a `.env` file.
3. Create the **backend** on Render (section 4). Set the required secrets, including the new Day 2 database/token/email values; for now `ALLOWED_ORIGINS` can be `http://localhost:5173`.
4. Open `https://<your-api>.onrender.com/health` and check it says `ok`.
5. Create the **frontend** on Vercel (section 5) with `VITE_API_BASE_URL` = your Render URL.
6. Copy your Vercel URL into `ALLOWED_ORIGINS` on Render and let it redeploy (section 6).
7. Open your Vercel URL and go through the checklist (section 7).
8. Remember: on the free plan documents disappear when the server restarts or sleeps; just upload them again (section 3).

---

## 0. How the pieces fit

```
Browser ──► Vercel  (static files: the React app; no secrets)
   │
   └──────► Render  (the API: uploads, FAISS indexes, Gemini calls; all secrets live here)
                 └──► Google Gemini
```

The browser talks to the API directly. That is why the API must list the frontend's address in
`ALLOWED_ORIGINS` (CORS), and why the frontend must be built with the API's address.

---

## 1. Environment variables

### Backend (set on Render; locally in `backend/.env`)

| Variable | Required? | Example value | Notes |
|---|---|---|---|
| `APP_ENV` | **Yes** on Render | `production` | `development` (default) or `production`. Anything else is refused. In production the server refuses to start when a secret is missing, hides `/docs`, and writes JSON logs. Set in `render.yaml`. |
| `INDEX_SIGNING_KEY` | **Yes** | *(48+ random characters)* | **Secret.** Generate a new one for production (section 1.1). At least 32 characters. |
| `GOOGLE_API_KEY` | **Yes** | `AIza...` | **Secret.** Gemini key (section 2). |
| `ALLOWED_ORIGINS` | **Yes** in production | `https://documind-demo.vercel.app` | Comma-separated exact frontend URLs. `https://` + host only: no path, no trailing `/`, never `*`. |
| `PORT` | Set by Render | `10000` | Not set by you. The start command uses it. Locally you pass `--port 8000`. |
| `PYTHON_VERSION` | **Yes** on Render | `3.11.11` | Render needs the **full** `x.y.z` version in this variable. Already in `render.yaml`. The file `.python-version` (repo root) says the same thing as a second safety net; if both exist, the variable wins. Keep them equal. |
| `STORAGE_DIR` | Only with a persistent disk | `/var/data/documind` | Where uploads and indexes are saved. Must be on the mounted disk (Option B). |
| `GEMINI_TEXT_MODEL` | Optional | `gemini-3.8-flash` | Model that writes answers. Default is the value from Phase 3. **Not yet tested against the real API.** |
| `GEMINI_EMBEDDING_MODEL` | Optional | `gemini-embedding-001` | |
| `EMBEDDING_DIMENSIONS` | Optional | `768` | Changing it means re-uploading everything. |
| `LOG_LEVEL` | Optional | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`. |
| `CHAT_RATE_LIMIT_PER_MINUTE` | Optional | `10` | Questions per session per minute. |
| `GLOBAL_AI_RATE_LIMIT_PER_MINUTE` | Optional | `60` | One ceiling for **all** sessions together (questions + uploads). |
| `DATABASE_URL` | **Yes** in production | `postgresql://user:pass@host:5432/db?sslmode=require` | PostgreSQL/Neon. The auth schema is created idempotently on first connection. **Not verified live here.** |
| `JWT_SECRET` | **Yes** in production | *(48+ random characters)* | **Secret.** Signs access tokens. Generate a fresh one, at least 32 characters. |
| `EMAIL_PROVIDER` | **Yes** in production | `resend` | `resend` or `smtp`. An empty value makes the server refuse to start in production. |
| `RESEND_API_KEY`, `EMAIL_FROM` | **Yes** with `EMAIL_PROVIDER=resend` | `re_...`, `DocuMind <noreply@your-domain>` | **Secret** key plus a verified sender. |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM`, `SMTP_USE_TLS` | **Yes** with `EMAIL_PROVIDER=smtp` | see `backend/.env.example` | Standard STARTTLS delivery. |
| `EMAIL_VERIFICATION_BASE_URL`, `PASSWORD_RESET_BASE_URL` | **Yes** in production | `https://your-frontend.vercel.app/verify-email` | Must be HTTPS (localhost is allowed only in development). |
| `AUTH_IP_RATE_LIMIT_PER_MINUTE`, `AUTH_EMAIL_RATE_LIMIT_PER_MINUTE` | Optional | `30` / `10` | In-memory limits for expensive auth work. |
| `UPLOAD_RATE_LIMIT_PER_MINUTE`, `MAX_FILE_SIZE_MB`, `MAX_FILES_PER_UPLOAD`, `MAX_DOCUMENTS_PER_SESSION`, `TOP_K`, `MIN_RELEVANCE_SCORE`, `MAX_QUESTION_LENGTH`, ... | Optional | see `backend/.env.example` | Phase 2/3 tuning; defaults are fine. |

### Frontend (set on Vercel; locally in `frontend/.env`)

| Variable | Required? | Example value | Notes |
|---|---|---|---|
| `VITE_API_BASE_URL` | **Yes** on Vercel | `https://documind-api.onrender.com` | Your Render URL: `https://`, no trailing `/`. Everything in a `VITE_` variable ends up **public in the browser**, so never put a secret here. |

> **What the two secret-looking names mean.** `GOOGLE_API_KEY` is the key for the **Gemini API** (many guides
> call it `GEMINI_API_KEY`; in DocuMind the name is `GOOGLE_API_KEY` and must not be changed). `VITE_API_BASE_URL`
> is the **address of your backend** (many guides call it `VITE_API_URL`; here it is `VITE_API_BASE_URL`).

> **Vite bakes this value into the built files at build time.** Changing `VITE_API_BASE_URL` on
> Vercel does nothing until you **redeploy** (a new build). In a production build there is no
> `localhost` fallback: if the variable is missing, the page shows "API address: Not set".

### 1.1 Generate the signing key

Windows CMD (or any terminal with Python):

```
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Copy the output into Render's `INDEX_SIGNING_KEY` field. Use a **different** key from your local one.
Never commit it, never paste it into chats. If you change it later, existing indexes fail their
integrity check and users must re-upload (this is intended).

---

## 2. Get and restrict a Gemini API key

1. Open https://aistudio.google.com/apikey and sign in.
2. Click **Create API key** and copy it. It is shown in AI Studio; you can always create another.
3. Paste it into Render as `GOOGLE_API_KEY` (section 4). **Only there.** Not in the frontend, not in
   Git, not in screenshots.
4. **Restrict it** (recommended). AI Studio keys are Google Cloud API keys, so you can edit them in the
   Google Cloud Console (**APIs & Services → Credentials** → your key → **API restrictions** →
   *Restrict key* → select only the **Generative Language API**). Do **not** use "HTTP referrer"
   restrictions: this key is used by the *server*, not by a browser. IP restrictions are not
   practical on Render's free plan because outbound IP addresses are shared and can change.
5. **Control the cost.** Anyone who has your website's address can make the server call Gemini
   (see section 9). Set a quota or a budget alert in Google Cloud / AI Studio, and check usage after you
   share the link. If the key leaks, delete it in AI Studio and create a new one.

---

## 3. Choose how to host the backend (read before deploying)

DocuMind keeps uploaded files and FAISS search indexes **on the server's disk**, in memory-resident
locks, and does background work inside the server process. That drives the hosting choice:

| Requirement | What it means | Render **free** | Render **paid** + disk |
|---|---|---|---|
| Disk that survives restarts | Indexes and uploads live in files | **No.** Ephemeral: wiped on every restart, redeploy and idle spin-down | **Yes**, with a persistent disk |
| One process only | Locks / rate limits / background jobs are in-memory | Yes | Yes (a disk forces exactly one instance) |
| Memory | numpy + FAISS + PDF parsing + embedding batches | About 512 MB RAM, shared 0.1 CPU (check Render's pricing page; the free-instances page does not list it). See note | Choose a plan with more RAM if needed |
| Request time | Uploads and Gemini answers can take tens of seconds | The app uses its own timeouts (answer 40 s; frontend waits up to 100 s) | Same |
| Cold start | The first request after idle waits for the server to boot | Spins down after 15 min idle; waking takes about a minute | No spin-down on paid plans |

Facts above are from Render's documentation (free instances, persistent disks) at the time of writing.
**Confirm them on https://render.com/pricing and https://render.com/docs/free.**

*Memory note:* the author measured the idle server at about **81 MB** on a laptop-class Linux box.
Memory while processing a large PDF or many chunks was **not** measured. If the free 512 MB runs out you will
see the service restart in the Render logs; the fix is a bigger plan or smaller limits
(`MAX_PDF_PAGES`, `MAX_FILE_SIZE_MB`, `EMBEDDING_BATCH_SIZE`).

**Chosen setup for the portfolio deployment: Option A (Render free, ephemeral).** It costs nothing and is
enough to show the project. Visitors must **upload their documents again** after every restart, redeploy or
sleep. Option B (paid plan + persistent disk) is documented below as a **future upgrade**; nothing in the code has
to change for it (only `STORAGE_DIR` and a disk).

### The two options

**Option A: free tier, ephemeral (good for demos and portfolios).**
Costs nothing. Whenever the service restarts, redeploys or spins down after 15 minutes without traffic,
**all uploaded documents and indexes are lost.** The browser still holds a session ID, but its folder
is gone, so the list is empty and the user must **upload again**. The page already says "Documents may
need re-uploading after the server restarts."

**Option B: paid plan with a persistent disk (documents survive).**
Needs a paid Render plan (the Starter plan is the smallest; **check current pricing**). You attach a disk
at, for example, `/var/data`, and set `STORAGE_DIR=/var/data/documind`. Documents then survive restarts and
redeploys. Trade-offs: the service is limited to one instance, and every deploy has a short downtime
(Render stops the old instance before starting the new one). The disk is not shared and not backed up by
this app. **Sessions are still never cleaned up**, so the disk slowly fills (section 9).

### Why one worker (do not raise it)

The start command contains `--workers 1` on purpose. With several worker processes, each process has its
**own** memory: the per-session lock that protects `documents.json` / `index.faiss` would not work across
processes (two processes could read-modify-write the same files at the same time and lose an update or
fail the integrity check), and the rate limits would be counted separately per process. Files are written
atomically, which limits damage, but one worker is the safe default and is plenty for a demo. (This is
reasoning from the code, not a load test.) If you ever need more capacity, scale **up** (a bigger instance),
not out.

---

## 4. Deploy the backend on Render

Deploy the **backend first**, because the frontend needs its address.

### 4.1 Put the project on GitHub
Render and Vercel deploy from a Git repository. Create a repository and push the project (the folder that
contains `backend/`, `frontend/`, `render.yaml` and `.python-version`). The `.gitignore` keeps `.env`, `node_modules`, `dist` and
runtime data out. **Check that no `.env` file was committed.**

### 4.2 Create the service

*Easiest: Blueprint.* In Render: **New → Blueprint**, pick the repository. Render reads `render.yaml` and
asks you for the three values marked "sync: false". Continue with 4.3.

*Manual:* **New → Web Service**, pick the repository, then fill in:

| Field | Value |
|---|---|
| Name | `documind-api` (this becomes `https://documind-api.onrender.com`; if the name is taken Render adds a suffix, so use the URL it shows) |
| Language / Runtime | Python 3 |
| Branch | your main branch |
| **Root Directory** | `backend` |
| **Build Command** | `pip install -r requirements.txt` |
| **Start Command** | `uvicorn app.main:app --host 0.0.0.0 --port $PORT --workers 1` |
| Instance Type | Free (Option A) or a paid type (Option B) |
| **Health Check Path** (Settings → Health Checks) | `/health` |

### 4.3 Environment variables (Environment tab)

| Key | Value |
|---|---|
| `PYTHON_VERSION` | `3.11.11` (full version required) |
| `APP_ENV` | `production` |
| `INDEX_SIGNING_KEY` | the key from section 1.1 |
| `GOOGLE_API_KEY` | the key from section 2 |
| `ALLOWED_ORIGINS` | **for now** `http://localhost:5173` (you will replace it in section 6; the server refuses to start in production if this is not set, and a localhost value is allowed so the first deploy can succeed) |
| `DATABASE_URL` | your PostgreSQL/Neon connection string |
| `JWT_SECRET` | a freshly generated 32+ character secret |
| `EMAIL_PROVIDER` | `resend` (or `smtp` if you use SMTP) |
| `RESEND_API_KEY`, `EMAIL_FROM` | your Resend key and verified sender (use the SMTP rows instead if `EMAIL_PROVIDER=smtp`) |
| `EMAIL_VERIFICATION_BASE_URL`, `PASSWORD_RESET_BASE_URL` | **for now** `http://localhost:5173/verify-email` / `.../reset-password`; replace with HTTPS Vercel URLs in section 6 |

Option B only: also add `STORAGE_DIR` = `/var/data/documind`, and under **Disks → Add Disk** use
Name `documind-data`, Mount Path `/var/data`, Size `1` GB (you can enlarge a disk later but never shrink it).

### 4.4 Deploy and check

Click **Create / Deploy**. When the log says the service is live, open
`https://<your-service>.onrender.com/health`. Expect:

```json
{"status":"ok","version":"1.0.0","index_integrity":"configured"}
```

If the deploy fails, read the log. A message starting with `DocuMind will not start in production` lists
exactly which setting is wrong.

---

## 5. Deploy the frontend on Vercel

1. Vercel → **Add New → Project** → import the same repository.
2. Fill in:

| Field | Value |
|---|---|
| Framework Preset | Vite (usually detected automatically) |
| **Root Directory** | `frontend` |
| **Build Command** | `npm run build` |
| **Output Directory** | `dist` |
| Install Command | leave the default (`npm install`) |
| Node.js version | 22.x (the project needs Node `^20.19` or `>=22.12`; set under Settings → General if needed) |

3. **Environment Variables** → add `VITE_API_BASE_URL` = your Render URL (`https://documind-api.onrender.com`,
   no trailing slash), for the **Production** environment.
4. Click **Deploy**. Note your URL, e.g. `https://documind-demo.vercel.app`.

The app is a single page with no client-side routes, so `frontend/vercel.json` (a rewrite to
`index.html`) is not strictly needed; it is harmless and was kept from Phase 1.

---

## 6. Connect them

1. Back on Render → your service → **Environment** → set
   `ALLOWED_ORIGINS` = `https://documind-demo.vercel.app` (your real Vercel URL; add more URLs separated
   by commas, e.g. a custom domain). Exact URL: `https://`, no `/` at the end, no path.
   Also set `EMAIL_VERIFICATION_BASE_URL` = `https://documind-demo.vercel.app/verify-email` and
   `PASSWORD_RESET_BASE_URL` = `https://documind-demo.vercel.app/reset-password` (use your real URL;
   the server refuses to start in production if these still use plain `http://` on a remote host).
2. Save. Render redeploys (Option A: this also wipes any test documents).
3. If you later change `VITE_API_BASE_URL` on Vercel, **redeploy the frontend** (Deployments → ⋯ →
   Redeploy), because the value is baked in at build time.

Vercel "preview" deployments have different URLs. They will be blocked by CORS unless you add each one to
`ALLOWED_ORIGINS`. Test on the production URL.

---

### 6.1 What visitors see when the free server is asleep (Phase 5)

The first visit after 15 quiet minutes wakes the server, which takes about a minute. DocuMind handles this:
- Before the first request, the website calls `/health` again and again (every 3 seconds, for up to about 100
  seconds) until the server answers. Meanwhile an amber banner says **"The server is waking up…"**.
- Only then does the real request (list documents, upload, question) go out. This is on purpose: repeating an
  upload or a question automatically could run it twice and cost Gemini quota.
- If the server still does not answer, the page says it did not wake up in time and suggests checking
  `VITE_API_BASE_URL` and `ALLOWED_ORIGINS` (a wrong setting looks exactly like a sleeping server from the browser).
- A server that wakes up has an **empty disk**: the document list will be empty, so upload again.
- Before a demo, open `https://<your-api>/health` a minute early to wake it.
This behaviour is covered by 8 automated tests of the waiting logic (`frontend/tests/wake.test.mjs`); it has
**not** been tried against a real sleeping Render server.

---
## 7. Verification checklist

Use a second browser profile or a private window to simulate a second user.

- [ ] **Health:** open `https://<api>/health` → `{"status":"ok", ..., "index_integrity":"configured"}`.
- [ ] **Docs are hidden:** `https://<api>/docs` → `404`.
- [ ] **Frontend loads** at the Vercel URL; status box says **Backend: Connected** and shows the right
      **API address** (not "Not set", not `localhost`).
- [ ] **Upload:** drop a small PDF. Status goes `uploaded → processing → ready`.
- [ ] **Ask:** ask a question that the document answers. You get an answer with sources. Ask something the
      document does not cover: you get *"I couldn't find this information in your uploaded documents."*
- [ ] **Session isolation:** in a **private window** (new session ID) the document list is empty and
      questions say there are no documents. Your first window still shows its document.
- [ ] **Persistence (know what to expect):** Option A: after a redeploy/restart the list is empty (re-upload).
      Option B: documents are still there.
- [ ] **Rate limit (optional):** send more than 10 questions in a minute from one window: you should get
      a "too quickly" message.
- [ ] **Cold start:** after 15+ minutes of no use, open the site. You see "The server is waking up…" and then
      the page works without a manual reload.
- [ ] **Browser console (F12):** no red CORS errors.

Quick command-line checks (Windows CMD):

```
curl.exe -i https://<api>/health
curl.exe -i https://<api>/documents
curl.exe -i -X OPTIONS https://<api>/chat -H "Origin: https://<your-vercel-url>" -H "Access-Control-Request-Method: POST" -H "Access-Control-Request-Headers: content-type,x-session-id"
```

The second one should answer `400 MISSING_SESSION_ID` (proof the API is up and checks sessions). The third should
return `200` with `access-control-allow-origin: https://<your-vercel-url>`.

---

## 8. Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| Browser console: *blocked by CORS policy* | `ALLOWED_ORIGINS` on Render does not contain the **exact** Vercel URL you are visiting (scheme, host, no trailing `/`). Fix it and let Render redeploy. Preview URLs need their own entry. |
| Banner **"The server is waking up…"** | Normal on the free plan after idle time. Wait up to a minute. If it ends with "did not wake up in time", press *Check again*, then see the next rows. |
| Page says **"Cannot reach the backend"** / **"did not wake up in time"** / **"Failed to fetch"** / Network Error | (1) Render free instance is still waking up (about a minute); click *Check again*. (2) `VITE_API_BASE_URL` is wrong or has a typo (check "API address" on the page). (3) CORS (previous row). (4) The service crashed: read the Render logs. |
| "API address: **Not set**" | `VITE_API_BASE_URL` was missing **when the site was built**. Add it on Vercel, then **redeploy**. |
| Page shows the API address as `localhost` | You are running `npm run dev` locally, or an old build is cached. A production build never falls back to localhost. |
| **404 when refreshing** a page on Vercel | The app has only one page, so this should not happen. If you add routes later, keep the rewrite in `frontend/vercel.json`. |
| Render deploy fails: *DocuMind will not start in production* | The log lists the missing/placeholder setting (`INDEX_SIGNING_KEY`, `GOOGLE_API_KEY`, `ALLOWED_ORIGINS`, `DATABASE_URL`, `JWT_SECRET`, `EMAIL_PROVIDER`, email credentials or HTTPS link URLs). Fix it in the Environment tab. |
| Render says the Python version is invalid, or the build uses the wrong Python | `PYTHON_VERSION` must be a full version like `3.11.11`, not `3.11`. Make sure `.python-version` is in the **root** of the repository and says `3.11.11`. (Render's default for new services is newer than 3.11, so this matters.) |
| Deploy "timed out" waiting for health | Check the start command contains `--host 0.0.0.0 --port $PORT` and the health check path is `/health`. |
| **Cold start**: first request is very slow | Free instances sleep after 15 minutes without traffic and need about a minute to wake. The website shows a "waking up" banner and waits up to about 100 s (section 6.1). Wake the service before a demo by opening `/health`. Paid plans do not sleep. |
| **413** when uploading | The file is bigger than `MAX_FILE_SIZE_MB` (10 MB), or the whole request is over the body limit. Use a smaller file. (The app enforces this itself; it does not depend on the host.) |
| **429 RATE_LIMITED** | Too many uploads/questions in a minute (per session or for everyone together). Wait a minute. Raise `CHAT_RATE_LIMIT_PER_MINUTE` / `GLOBAL_AI_RATE_LIMIT_PER_MINUTE` only if you accept the Gemini cost. |
| **Documents vanished** / empty list after a while | Option A (free): the server restarted or slept and wiped its disk. Re-upload, or use Option B. |
| **INDEX_INTEGRITY_FAILED** ("failed its integrity check", invalid or missing signature) | The saved files do not match their signature. Causes: `INDEX_SIGNING_KEY` was changed; files were copied between environments; a file was edited. Delete the documents and upload again, or clear the site's data to get a new session ID. |
| `EMBEDDING_NOT_CONFIGURED` / `AI_AUTH_FAILED` | `GOOGLE_API_KEY` missing, wrong or restricted too much (the *Generative Language API* must be allowed). |
| `AI_MODEL_NOT_FOUND` | Your key cannot use `GEMINI_TEXT_MODEL`. Pick a model your key supports and set the variable. |
| `AI_RATE_LIMITED` | Gemini's own quota. Wait, or check your plan in AI Studio. |
| Service restarts by itself | Probably out of memory on the free plan (see section 3). Check the Render metrics and logs. |

Where are the logs? Render → your service → **Logs**. In production each line is a JSON object with `time`,
`level`, `logger`, `message` (and `exception` for errors). Keys, document text and questions are never logged.

---

## 9. Security notes and remaining limitations

**What the app already does:** per-session folders and 404-for-other-sessions; UUID v4 session IDs checked on
every request; signed, verified indexes; file type checked by extension, MIME type, magic bytes and by
opening the file; sanitized names; size limits enforced while reading; request-body limits in the app; generic
error messages (details only in the server log); explicit CORS list; secrets only in backend environment
variables (the frontend bundle contains only the public API URL); rate limits on uploads and questions; docs
switched off in production; startup refuses unsafe configuration.

**Remaining security limitations (plain language):**

1. **No login.** The session ID is like a ticket stub, not a password. Anyone who has a session ID can see that
   session's documents. Nobody else can guess one (they are random), but if one leaks, treat the documents as
   exposed.
2. **Anyone with the website address can spend your Gemini quota.** The rate limits slow this down but cannot
   stop a determined person: a session ID is created by the browser, so only the *shared* ceiling
   (`GLOBAL_AI_RATE_LIMIT_PER_MINUTE`) really protects you. The limits are counted in memory, per process, and
   reset on restart. Set a budget/quota in Google Cloud.
3. **Nothing is ever cleaned up.** Sessions, uploaded files and FAISS indexes are never deleted automatically
   (a user can delete their own documents; nobody deletes whole abandoned sessions). On a persistent disk this
   slowly fills it, and someone creating many sessions could fill it on purpose (limits: 20 documents per session
   and 10 MB per file, but unlimited sessions). On the free plan a restart clears everything anyway.
4. **No per-visitor (IP) limiting.** Behind Render's proxy the real visitor IP needs extra trusted-proxy setup that
   was not added. The shared ceiling is the safety net.
5. **Prompt injection cannot be fully prevented.** A document with hidden instructions might influence an answer
   (mitigations are in place, see README section 7). Check important answers against the cited source.
6. **Uploaded documents are sent to Google's Gemini API** to be embedded and to answer questions. Do not upload
   confidential material unless that is acceptable under your Google API terms.
7. **Files are stored unencrypted on the server's disk** (they are signed, not encrypted).
8. **No audit trail of who did what** (and no accounts, by design).
9. **Real Gemini behaviour, browser behaviour and cloud deployment have not been tested by the author.** The
   default model name `gemini-3.8-flash` in particular has never been called against the real API.
