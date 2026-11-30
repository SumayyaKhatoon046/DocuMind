# Bug Fix Report — Phase B

Date: 2026-11-30  
Policy followed: preserve Antigravity's working code, edit only the smallest relevant locations, add regression tests, log commands/exit codes/outputs, make no real Gemini calls.

## Summary

| Finding | Status | Fix / verification |
|---|---|---|
| AUD-01 | **COMPLETE (preserved)** | Antigravity's `backend/app/errors.py` restoration retained; final suite verifies error shapes. |
| NEW-01 | **FIXED** | `test_integrity.py` reads source as UTF-8; Windows CP1252 failure removed. |
| AUD-03 | **FIXED** | Document cap re-checked inside `session_lock`; deterministic 10× race test passes. |
| AUD-04 | **FIXED** | “Check again” now also refreshes a stuck document list; 3 new Node tests pass. |
| AUD-05 | **FIXED in README** | Error codes, FAISS type, polling behaviour, Python versions, and model verification status corrected. |
| AUD-06 | **FIXED** | Forged ZIP entries with zero compressed size are rejected; new regression test passes. |
| AUD-09 | **FIXED** | DELETE response returns the canonical UUID from the service; new regression test passes. |
| AUD-11 | **FIXED** | Bracketed IPv6 localhost origins parsed correctly; new regression test passes. |
| AUD-02 | **COMPLETED** | Live mocked-Gemini HTTP and Playwright browser integration added and passing. |

## Detailed changes

### AUD-01 — errors.py restoration (Antigravity, preserved)

- File: `backend/app/errors.py`.
- Existing implementation: `AppError`, `error_body`, and `register_error_handlers` covering `AppError`, validation errors, 404/405/413 HTTP exceptions, and generic 500 errors.
- No source change was made to this file during Phase B verification.
- Evidence: `qa_logs/baseline_backend_test.log` (pre-fix collection failure) vs `qa_logs/final_backend_regression.log` (303 passed).

### NEW-01 — Windows test encoding failure

- File changed: `backend/tests/test_integrity.py`.
- Change: `py.read_text()` → `py.read_text(encoding="utf-8")`.
- Cause: `backend/app/processing/cleaning.py` legitimately contains zero-width Unicode characters; the Windows default CP1252 decoder raised `UnicodeDecodeError`.
- Targeted evidence: `qa_logs/fix_new01_integrity_test.log` — 8 passed, exit 0.

### AUD-03 — concurrent upload cap bypass

- Files changed: `backend/app/services/documents.py`, `backend/tests/test_documents_api.py`.
- Implementation: `register()` re-checks `len(docs) + len(saved)` under `session_lock` and raises `400 DOCUMENT_LIMIT_REACHED` before writing. The existing failure path already removes saved upload files.
- Test: a `threading.Barrier` releases four `save_uploads()` calls together after they all pass the unlocked pre-check; exactly one succeeds, three raise `DOCUMENT_LIMIT_REACHED`, the registry contains one document, and only the winner's file remains. Parameterised 10 times.
- Evidence: `qa_logs/fix_aud03_concurrent_limit_final.log` — 11 passed, exit 0.
- Note: the first two test drafts failed because this Starlette version constructs `UploadFile` with `headers`, not `content_type`, and because `list_documents` is called via `asyncio.to_thread`; both were corrected in the test only, not in production code.

### AUD-04 — stuck document-list error after “Check again”

- Files changed: `frontend/src/pages/ChatPage.jsx`; added `frontend/src/utils/recheck.js` and `frontend/tests/recheck.test.mjs`.
- Implementation: `recheck({check, refresh, hasListError})` calls the health probe first, then calls `docs.refresh()` only if a document-list error is present. `ChatPage` wires this to the existing button.
- Existing `useDocuments.refresh` already clears `listError` on success, so no hook logic was rewritten.
- Evidence: `qa_logs/fix_aud04_recheck.log` and `qa_logs/final_frontend_unit.log` — 11 passed, exit 0.

### AUD-05 — documentation discrepancies

- File changed: `README.md` only. `CHANGELOG.md` was not modified.
- Corrections:
  - `/health` documented as requiring no session header and returning `status`, `version`, and `index_integrity`.
  - Added `404 NOT_FOUND`, `405 METHOD_NOT_ALLOWED`, and `503 STORAGE_UNAVAILABLE`.
  - Added `DOCUMENT_TOO_LARGE` to background document failure codes.
  - FAISS wording changed to `IndexIDMap2` wrapping `IndexFlatIP` in both architecture sections.
  - `/documents/{id}/status` is documented as available, with an explicit note that the frontend polls `GET /documents`.
  - Python version notes now state deployment pins 3.11.11, requirements mentions 3.11.18, and local QA used 3.11.9.
  - `GEMINI_TEXT_MODEL=gemini-3.8-flash` is explicitly marked as not live-verified; the value itself was not changed.
- Route verification command and output: `qa_logs/readme_route_verification.log` — all 7 application routes match the README table.
- `CHANGELOG.md` still claims `errors.py` was restored in Phase 4; this is documented here and in `FINAL_QA_REPORT.md` rather than changing history.

### AUD-06 — ZIP ratio check bypass

- Files changed: `backend/app/security/uploads.py`, `backend/tests/test_upload_validation.py`.
- Implementation: an entry with `compress_size == 0` and `file_size > 0` is rejected as `422 ZIP_BOMB_SUSPECTED` before the ratio division.
- Test: builds a real DOCX ZIP, forges zero compressed size in both local and central headers, and asserts rejection.
- Evidence: `qa_logs/fix_aud06_zip_header.log` — 26 passed, exit 0.

### AUD-09 — DELETE echoes raw path ID

- Files changed: `backend/app/services/documents.py`, `backend/app/api/documents.py`, `backend/tests/test_documents_api.py`.
- Implementation: `service.delete_document()` returns its canonicalized UUID; the API returns that value instead of the raw path parameter.
- Test: deletes using an uppercase UUID and asserts the response ID is lowercase/canonical and the document is gone.
- Evidence: `qa_logs/fix_aud09_delete_canonical.log` — 42 passed, exit 0.

### AUD-11 — bracketed IPv6 origin misparsed

- Files changed: `backend/app/startup_checks.py`, `backend/tests/test_production.py`.
- Implementation: `_is_local()` uses `urllib.parse.urlsplit().hostname`, so `http://[::1]:5173` is recognized as local.
- Evidence: `qa_logs/fix_aud11_ipv6_origin.log` — 57 passed, exit 0.

### AUD-02 — integration/security verification

- Added `backend/tests/test_http_integration.py`, `frontend/playwright.config.js`, `frontend/e2e/documind.spec.js`, and the `test:e2e` npm script.
- Installed `pip-audit` into `backend/.venv` and `@playwright/test` into `frontend` with Chromium browser binaries.
- Real HTTP and real browser flows pass with mocked Gemini; see `INTEGRATION_TEST_REPORT.md` and `SECURITY_AUDIT.md`.

## Final verification

- `final_backend_regression.log`: 303 passed, exit 0.
- `final_frontend_unit.log`: 11 passed, exit 0.
- `final_e2e_playwright.log`: 1 passed, exit 0.
- `final_frontend_build.log`: build succeeds, exit 0.
- `final_npm_audit.log` and `security_pip_audit.log`: 0 known vulnerabilities.

No source file was reverted, and no original project file, dependency directory, build output, or QA log was deleted.
