# DocuMind Phase 5 — Project Audit Report (Phase A)

**Target:** `D:\DocuMind\documind_phase5\documind`  
**Specs reviewed:** `README.md`, `DEPLOYMENT.md`, `CHANGELOG.md`  
**Audit mode:** Read-only (no application source files modified)

---

## 1. Local Environment

| Component | Observed | Spec / Config | Status |
|---|---|---|---|
| OS / Shell | Windows (PowerShell) | Windows | Compatible |
| Python (system & venv) | Python `3.11.9` (`py -3.11`) | `3.11.11` (`.python-version`, `render.yaml`); `3.11.18` noted in `requirements.txt` | Patch version differs (`3.11.9` vs `3.11.11`); same 3.11 ABI/minor series. `.python-version` not modified. |
| Node.js | `v24.13.1` | Node 22 LTS (`README.md`); `^20.19.0 \|\| >=22.12.0` (`frontend/package.json`) | Newer major (`v24.13.1` satisfies `>=22.12.0`; Vite 8.4.0 build and `node --test` work). |
| npm | `11.10.0` | — | Working |
| Git | Not a git repository (`fatal: not a git repository`) | — | No git repo present |
| Playwright | Not installed (`No module named 'playwright'`; not in `package.json`) | Optional if already available | Not available without installing (will ask before installing browsers/tools) |
| `pip-audit` | Not installed in Python or `.venv` | Optional if available | Not installed (will ask or report in Security Audit) |

---

## 2. Baseline Results (Unchanged Code)

All baseline command outputs are saved in `qa_logs/`.

| Check | Exact Command | Result | Log File |
|---|---|---|---|
| Preflight (clean tree, before `.venv`/`node_modules`/`dist`) | `python scripts\preflight.py` | **PASS** (16 passed, 0 failed) | `qa_logs/preflight_initial.log` |
| Frontend tests | `npm test` (in `frontend/`) | **PASS** (8/8 tests passed in 200.3ms) | `qa_logs/baseline_frontend_test.log` |
| Frontend production build | `npm --prefix frontend run build` | **PASS** (built `dist/` in 827ms; `dist/assets/index-CrCMMaFC.js` 303.48 kB, `index-C3oI2LiF.css` 11.57 kB) | `qa_logs/baseline_frontend_build.log` |
| Frontend dependency audit | `npm --prefix frontend audit` | **PASS** (`found 0 vulnerabilities`) | `qa_logs/baseline_npm_audit.log` |
| Backend tests | `.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider` (in `backend/`) | **FAIL** (exit code 1 — **12 collection errors**, 0 tests executed) | `qa_logs/baseline_backend_test.log` |

### Baseline Backend Failure Detail
Pytest failed to collect all 12 test modules due to:
- `ImportError: cannot import name 'AppError' from 'app.errors'` (11 test files)
- `ImportError: cannot import name 'register_error_handlers' from 'app.errors'` (`tests/test_body_limit.py`)

---

## 3. Audit Findings

### Critical

- **AUD-01 (Critical): `backend/app/errors.py` is corrupted (overwritten by `backend/app/processing/errors.py`)**
  - **Location:** `backend/app/errors.py` (lines 1–13)
  - **Evidence:** `backend/app/errors.py` currently contains only `PipelineError`, identical to `backend/app/processing/errors.py`. It is missing `AppError`, `error_body`, and `register_error_handlers`.
  - **Impact:** The FastAPI application (`app/main.py`) cannot import or start, and all 12 backend test files fail during pytest collection. Note that `CHANGELOG.md` (Phase 4) states this exact corruption had occurred in Phase 3 and been fixed in Phase 4, yet it is present again in the Phase 5 snapshot.
  - **Required fix:** Restore `backend/app/errors.py` with `AppError(status_code, code, message)`, `error_body(code, message)`, and `register_error_handlers(app)` handling `AppError`, `RequestValidationError` (`422 VALIDATION_ERROR`), `StarletteHTTPException` (`404 NOT_FOUND`, `405 METHOD_NOT_ALLOWED`, `413 PAYLOAD_TOO_LARGE` preserving detail, etc.), and unhandled `Exception` (`500 INTERNAL_ERROR` with generic message `"Something went wrong on the server."` and server-side logging via `documind` logger).

### High

- **AUD-02 (High): Untested runtime behavior of backend + frontend + integration once `errors.py` is restored**
  - **Location:** All backend routes, RAG pipeline, and frontend-to-backend integration flows.
  - **Evidence:** Because `backend/app/errors.py` blocks app startup and pytest collection, zero backend unit tests, zero end-to-end API tests, and zero frontend-backend integration tests could run in the baseline. Additionally, `frontend/tests/wake.test.mjs` only tests `wake.js` in isolation (no automated UI component or E2E browser tests exist).
  - **Impact:** Functional regressions in Phase 5 or incompatibilities with Python `3.11.9` / pinned wheels cannot be ruled out until `AUD-01` is fixed and full backend + live mocked-Gemini integration suites run.

### Medium

- **AUD-03 (Medium): Concurrent uploads in the same session can bypass `MAX_DOCUMENTS_PER_SESSION`**
  - **Location:** `backend/app/services/documents.py` lines 142–148 and 192–197
  - **Evidence:** `save_uploads` checks `len(existing) + len(files) > settings.max_documents_per_session` before streaming files without holding `session_lock`, and `register()` later acquires `session_lock` and appends `saved` without re-checking the session cap inside the lock.
  - **Impact:** Two simultaneous `POST /documents/upload` requests on the same session near the cap (e.g. 19/20 docs) can both pass the pre-check and persist >20 documents.

- **AUD-04 (Medium): Frontend "Check again" refreshes `/health` but does not refresh failed document list (`listError`)**
  - **Location:** `frontend/src/pages/ChatPage.jsx` lines 27–29, 91–98; `frontend/src/hooks/useDocuments.js`
  - **Evidence:** On initial mount when the backend is unreachable or wakes too slowly, both `useHealth` and `useDocuments` fail with `WAKE_FAILED_MESSAGE`. Clicking `Check again` calls `useHealth().check()` only; even if the backend becomes healthy, `docs.listError` stays stuck on the error message until a full page reload.
  - **Impact:** Users who hit a cold-start timeout and click `Check again` see `Backend: Connected` while the document panel still displays an error and blocks usage.

- **AUD-05 (Medium): Documentation discrepancies vs. code & local environment**
  - **Locations & details:**
    1. **Error codes omitted from `README.md`:** `README.md` §5 omits `503 STORAGE_UNAVAILABLE` (returned by `GET /health` in `backend/app/api/health.py:20`) and `404 NOT_FOUND` (unknown route in `test_health.py:24`), and the `failed` document `error_code` list on `README.md:177` omits `DOCUMENT_TOO_LARGE` (raised in `backend/app/processing/extraction.py:55,103`).
    2. **FAISS index type wording:** `README.md:17` states `IndexFlatIP`, whereas `backend/app/rag/vector_store.py:70` wraps it as `faiss.IndexIDMap2(faiss.IndexFlatIP(dimension))` to support per-document deletion.
    3. **Polling endpoint unused by frontend:** `README.md:152` and `frontend/src/services/api.js:100` define `GET /documents/{id}/status` as cheap status polling, whereas `frontend/src/hooks/useDocuments.js:42` polls `GET /documents` (`listDocuments`) every 2s instead.
    4. **Untested default Gemini text model:** `README.md:274`, `DEPLOYMENT.md:58,363`, `backend/.env.example:82`, and `backend/app/config.py:66` set `GEMINI_TEXT_MODEL=gemini-3.8-flash`, which `DEPLOYMENT.md` notes has never been tested against the live Gemini API.
    5. **Python patch version notes:** `.python-version` and `render.yaml` specify `3.11.11`, `backend/requirements.txt` comment cites `3.11.18`, and local Python is `3.11.9`.
    6. **`CHANGELOG.md` vs actual Phase 5 state:** `CHANGELOG.md:14` claims `backend/app/errors.py` was restored in Phase 4, which contradicts its corrupted state in Phase 5.

### Low

- **AUD-06 (Low): `check_docx_zip` ratio check skipped if `compress_size == 0`**
  - **Location:** `backend/app/security/uploads.py` line 126
  - **Evidence:** `if info.compress_size and info.file_size / info.compress_size > max_ratio:` skips the ratio check if a forged ZIP entry header reports `compress_size == 0` with `file_size > 0` (though `total > max_uncompressed_bytes` still bounds total declared size at 100 MB).

- **AUD-07 (Low): Missing validation bounds for several positive integer/float settings in `config.py`**
  - **Location:** `backend/app/config.py` lines 52–62, 96–116
  - **Evidence:** `_check_chunk_settings` validates chunking, `top_k`, `min_relevance_score`, timeouts, and chat rate limits, but does not reject `<= 0` for `max_file_size_mb`, `max_files_per_upload`, `max_documents_per_session`, `upload_rate_limit_per_minute`, `max_pdf_pages`, `max_extracted_chars`, or `embedding_dimensions`.

- **AUD-08 (Low): `session_lock` map `_locks` grows without eviction**
  - **Location:** `backend/app/services/locks.py` lines 10–15
  - **Evidence:** `_locks: dict[str, threading.RLock]` retains an entry per unique `session_id` for process lifetime (unlike `RateLimiter` which was updated in Phase 4 to sweep stale keys). Negligible per-lock footprint for demo traffic, but unbounded over long uptimes.

- **AUD-09 (Low): `DELETE /documents/{document_id}` echoes uncanonicalized `document_id` string**
  - **Location:** `backend/app/api/documents.py` lines 61–64
  - **Evidence:** `service.delete_document` canonicalizes `document_id`, while the route returns `DeleteResponse(deleted=True, document_id=document_id)` with the raw path string (e.g., uppercase UUID hex).

- **AUD-10 (Low): Local `.venv`, `node_modules`, and `dist` cause `scripts/preflight.py` check #1 to fail after local setup**
  - **Location:** `scripts/preflight.py` lines 47–50
  - **Evidence:** `preflight.py` passed 16/16 on the clean tree, and intentionally flags `backend/.venv`, `frontend/node_modules`, and `frontend/dist` so they are not zipped/shipped. Must be accounted for when running preflight locally vs. before packaging.

- **AUD-11 (Low): IPv6 `[::1]` origin with port fails `_is_local()` in `startup_checks.py`**
  - **Location:** `backend/app/startup_checks.py` lines 22–24
  - **Evidence:** `origin.split("://", 1)[-1].split(":", 1)[0]` yields `"["` for `http://[::1]:5173`, so `host.startswith("[::1]")` evaluates `False`.

---

## 4. Checklist Status (Pre-Fix Snapshot)

| Area | Status | Notes |
|---|---|---|
| Deployment readiness (`preflight.py`, `render.yaml`, `.python-version`, `DEPLOYMENT.md`, `wake.js`, `WakingBanner.jsx`, prod build) | **CONFIG VERIFIED** (preflight & build **PASS**; production startup checks **FAIL** to import due to `AUD-01`) | `localhost:8000` absent from production JS bundle (`axios` contains internal `http://localhost` fallback only when `window` is undefined). |
| Backend (endpoints, extraction, chunking, embeddings, FAISS, validation, error format) | **FAIL** | Blocked on `AUD-01` (`backend/app/errors.py` missing `AppError`, `error_body`, `register_error_handlers`). |
| Frontend (`wake.test.mjs`, Vite build, code inspection) | **PASS** (unit tests & build) / **NOT TESTED** (live UI & browser) | `wake.test.mjs` 8/8 PASS, `vite build` PASS. Live browser checks blocked on backend `AUD-01` and lack of Playwright. |
| Integration (Frontend + Backend + Mocked Gemini) | **FAIL / BLOCKED** | Blocked on `AUD-01` until `backend/app/errors.py` is restored. |
| Security (code inspection + `npm audit`) | **PASS** (`npm audit` 0 vulns) / **FAIL** (runtime security tests blocked on `AUD-01`; `pip-audit` not installed) | Code-level upload, zip-bomb, path traversal, HMAC signing, prompt-injection delimiters, CORS, rate limit, and scrubbing controls verified by inspection. |

---

## 5. Proposed Repair Plan (Phase B — Awaiting Approval)

| Priority | ID | Proposed Change | Files Touched |
|---|---|---|---|
| 1 (Critical) | AUD-01 | Restore `AppError`, `error_body`, and `register_error_handlers` (handling `AppError`, `RequestValidationError`, `StarletteHTTPException` incl. 404/405/413, and 500 `INTERNAL_ERROR` with server logging and scrubbed/generic JSON response). | `backend/app/errors.py` |
| 2 (High) | AUD-02 | Run the full existing pytest suite; fix any surfaced failures; add integration and security verification tests (mocked Gemini over real HTTP backend + real Vite-served/built frontend or HTTP client integration covering full Phase 5 integration checklist + prompt-injection test + tampered index test). | `backend/tests/*` (new/updated tests only if gaps found, or isolated integration test script in `qa_logs/` / `tests/`) |
| 3 (Medium) | AUD-03 | Re-check `len(docs) + len(saved) > settings.max_documents_per_session` inside `register()` under `session_lock` in `save_uploads` (cleaning up saved files if exceeded), and add a concurrency/limit test. | `backend/app/services/documents.py`, `backend/tests/test_documents_api.py` |
| 4 (Medium) | AUD-04 | (Optional UX fix — confirm if desired) When `Check again` succeeds in `ChatPage.jsx`, also trigger `docs.refresh()` if `docs.listError` is set so the document panel recovers without a page reload. | `frontend/src/pages/ChatPage.jsx` |
| 5 (Low) | AUD-06, AUD-09, AUD-11 | (Optional hardening — confirm if desired) Reject forged `compress_size == 0 && file_size > 0` in `check_docx_zip`; return canonical UUID from `DELETE /documents/{id}`; parse bracketed IPv6 host properly in `startup_checks._is_local`. | `backend/app/security/uploads.py`, `backend/app/api/documents.py`, `backend/app/startup_checks.py` |
| 6 (Docs) | AUD-05 | (Confirm before editing docs) Document the discovered README discrepancies (`STORAGE_UNAVAILABLE`, `NOT_FOUND`, `DOCUMENT_TOO_LARGE`, `IndexIDMap2`, `GEMINI_TEXT_MODEL` untested) or record them in the QA reports without altering specs. | `README.md` (only if approved) / QA reports |
| 7 (Final QA) | — | Run clean full regression (backend pytest, frontend `node --test`, `vite build`, live integration suite with mocked Gemini, security checks) and produce `BACKEND_TEST_REPORT.md`, `FRONTEND_TEST_REPORT.md`, `INTEGRATION_TEST_REPORT.md`, `SECURITY_AUDIT.md`, `BUG_FIX_REPORT.md`, `FINAL_QA_REPORT.md`. | Root report files + `qa_logs/` |
