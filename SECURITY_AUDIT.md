# Security Audit — Phase B, updated for Batch 1

Date: 2026-11-30 (Phase B); Batch 1 update 2026-12-10  
Method: automated dependency auditing, project preflight, backend security tests, live mocked-Gemini HTTP checks, and browser smoke testing. No real Gemini key or live deployment was used.

## Batch 1 update (2026-12-10)

Batch 1 hardened the controls below. All verification was local with mocked external
services (Gemini, object storage, email, HIBP range fetches); no live Neon, R2/Filebase,
Gemini, SMTP or HIBP call was made, and no migration was applied to a live database.

| Batch 1 control | State | Evidence |
|---|---|---|
| Auth rate-limit bypass via session-ID rotation | Mitigated: per-peer-IP limiter in addition to per-client/per-email/global; the session bucket remains rotatable, so the rotation-resistant ceilings are peer-IP/per-email/global (see DEPLOYMENT.md, "Auth rate limiting behind the proxy") (`app/auth/deps.py`, `app/main.py`) | `tests/test_batch1_group_a.py::test_task1_*` |
| Upload/chat limits bypassed by a second login session | Fixed: both limiters key by authenticated user ID | `test_task2_*` |
| Unbounded background processing | Bounded: per-process semaphore (`MAX_CONCURRENT_PROCESSING_JOBS`, default 2) around the whole processing job | `test_task3_*` |
| Oversized bodies on newer auth routes | Fixed: 16 KiB prefix limit for all of `/auth/` in `BodySizeLimitMiddleware` | `test_task4_*` |
| PostgreSQL document lifecycle drift | Status/error/chunk-count sync on processing/ready/failed via `update_status` in every document repository | `test_task5_*`, document-service paths |
| Corrupt/missing historical sessions blocking chat | Owner-authorized `DELETE /documents/{id}/purge` recovery (404 for non-owners, fail-closed retrieval unchanged) | `test_batch1_group_b.py::test_task6_*` |
| R2 transient failures / redundant downloads | GET/DELETE retried with backoff; `ensure_session` skips upload downloads the verified registry already matches locally | `test_task7_*`, `test_batch1_group_c.py::test_ensure_session_skips_*` |
| Redundant logout call after account deletion | Removed frontend-side; the delete response itself clears both cookies | `AccountPanel.jsx` (delete flow), backend delete route |
| Individual session revocation UI | Session list with per-session sign-out in the account panel | `AccountPanel.jsx`, `POST /auth/sessions/{id}/revoke` |
| Multi-worker production | Startup rejects `WEB_CONCURRENCY`/`GUNICORN_*`/`UVICORN_*` worker counts above 1 (process-local locks, gates, limiters, worker registry) | `app/startup_checks.py` |
| Security audit trail | Structured `SECURITY_AUDIT` lines (event/outcome/actor/session/reason; JSON fields in production) for login, MFA, password, session, deletion and purge events; never emails, passwords, tokens or content | `app/security/audit.py`, `test_batch1_group_c.py` audit tests |
| Credential stuffing / password guessing | Progressive per-account login backoff after repeated failures, doubling cooldown capped by settings, reset on success | `app/auth/backoff.py`, group C tests |
| Known-breached passwords | HIBP k-anonymity range check on signup/reset/change (production-on by default, fail-closed 503 when on and unreachable, explicit override via `BREACHED_PASSWORD_CHECK_ENABLED`) | `app/auth/breached.py`, group C tests |
| Account takeover after password theft | Optional TOTP MFA: AES-256-GCM-encrypted secrets (`003_mfa.sql`), single-use TOTP codes, challenge-token login step-up, disable requires password + code; plus single-use recovery codes (`004_mfa_recovery_codes.sql`, 10 issued at enrolment confirmation, only HMAC hashes stored): recovery login after a correct password consumes one code, deletes the remaining codes, disables MFA, revokes other sessions and requires re-enrolment; regeneration requires password + current TOTP | `app/auth/totp.py`, `app/auth/recovery.py`, `app/auth/service.py`, group C + `tests/test_mfa_recovery.py` + Playwright MFA test |
| Adversarial RAG (indirect injection in documents) | Document-embedded system-prompt extraction, forged markers and cross-document citations are withheld; legitimate discussion of an injection is accepted | `tests/test_batch1_adversarial_rag.py`, `tests/test_prompt_injection.py` |
| CI | GitHub Actions: backend pytest, frontend tests+build, Playwright (`.github/workflows/ci.yml`) | workflow file |
| Legacy `?token=` links | Fragment-only going forward; query form accepted until the **proposed, unratified 2027-06-30** sunset (README) | `frontend/src/auth/urlToken.js` |

Residual risks unchanged from Phase B, plus: TOTP secrets are only as safe as
`JWT_SECRET` — rotating it invalidates access and MFA-challenge tokens, makes TOTP
secrets undecryptable, and recovery-code hashes stop matching, so MFA re-enrolment is
required (see `docs/RUNBOOK.md` §4); the
breached-password check depends on HIBP availability in production and fails closed by
design; login backoff and rate limiters are per-process (single-worker assumption);
prompt injection remains mitigated, not eliminated.

Approval-gated (not performed in any Batch 1 session): applying migrations
`003_mfa.sql` and `004_mfa_recovery_codes.sql` (or any migration, in sequence 001–004)
to a live database, rotating `JWT_SECRET`/`INDEX_SIGNING_KEY`, live
backup/restore drills, contacting HIBP from a production deployment, and deploying.

## Results at a glance

| Area | Result | Evidence |
|---|---|---|
| Python dependency audit | **PASS — No known vulnerabilities** | `qa_logs/security_pip_audit.log` |
| npm dependency audit | **PASS — 0 vulnerabilities** | `qa_logs/final_npm_audit.log` |
| Secret/preflight scan | **PASS — no `.env` files, no keys or secrets found** | `qa_logs/final_preflight_rerun.log` |
| Preflight shipping-folder check | **FAIL — expected, environment-only** | `qa_logs/final_preflight_rerun.log` |
| Upload/structure security tests | **PASS — 26/26** | `qa_logs/fix_aud06_zip_header.log` |
| Production/startup/security tests | **PASS — 57/57** | `qa_logs/fix_aud11_ipv6_origin.log` |
| Integrity/security source scan | **PASS — 8/8** | `qa_logs/fix_new01_integrity_test.log` |
| Mocked Gemini raw-message/key leakage | **PASS — no leakage** | `qa_logs/integration_mock_gemini_http.log` |
| CORS/error-shape/session/body-limit live checks | **PASS** | same integration log |

## Dependency tooling

`pip-audit` was installed into `backend\.venv` and run against `backend/requirements.txt`:

```text
.\.venv\Scripts\python.exe -m pip_audit -r requirements.txt --format json
Exit code: 0
No known vulnerabilities found
```

`@playwright/test` was installed into the frontend project-local environment. `npm audit` remains clean after that addition.

## The one preflight FAIL

`scripts/preflight.py` reports 15 PASS and 1 FAIL. The single failure asks to remove `backend/.venv`, `frontend/node_modules`, `frontend/dist`, and generated `__pycache__` folders before shipping. These files were intentionally preserved by instruction because they are the working local environments/build output. This is an environment-hygiene finding, not a source, dependency, or runtime-security defect. It must be resolved when packaging/shipping the repository, not by deleting the preserved artifacts during this Phase B pass.

## Verified controls

- **Secrets:** no `.env` files in the project tree; no hardcoded API keys or signing keys detected by preflight. Dummy keys used in tests are constructed or located under `tests/` paths.
- **Error responses:** uniform `{"error": {"code", "message"}}`; unexpected errors return generic `INTERNAL_ERROR`; unknown route returns `NOT_FOUND`; 405 is `METHOD_NOT_ALLOWED`.
- **Silent leakage:** mocked Gemini HTTP error bodies containing `SECRET-RAW-MESSAGE` and the dummy key are never returned to clients.
- **Input validation:** MIME/extension/magic-byte agreement, size limits while streaming, PDF/DOCX structure checks, encrypted-file rejection, ZIP entry/total-size/ratio limits, and forged zero-compressed-size rejection.
- **Path/session safety:** server-generated UUID names; canonical UUID parsing before paths; another session's document returns 404; DELETE now echoes the canonical UUID.
- **Index integrity:** signature verification, no unsafe Python deserialization, and session-binding checks.
- **Prompt/document isolation:** retrieved text is labelled untrusted inside random-token delimiters; only `ready` documents owned by the authenticated account — across that account's login sessions — are searched. Another account's documents are never searched or cited (unknown/unowned IDs return 404), and chat fails closed with `503 SEARCH_UNAVAILABLE` if any owned session's registry/index is missing, corrupt, or dimension-mismatched.
- **CORS and limits:** exact configured origins only; per-session and shared rate limits; separate small `/chat` body limit.
- **Production mode:** startup fails fast on missing/placeholder secrets and bad origins; bracketed IPv6 localhost is now handled correctly; docs are hidden.

## Residual risks / accepted limitations

1. **Live deployment not verified** — Render/Vercel configuration was inspected but not exercised.
2. **Real Gemini model not verified** — `GEMINI_TEXT_MODEL` was deliberately not changed; its default remains untested against the live API.
3. **Prompt injection cannot be eliminated** — controls reduce but do not remove document-borne instructions.
4. **Production session ownership is account-bound** — in production, document/chat access requires a valid access token whose session matches the `X-Session-ID` and belongs to the authenticated account (another account's session/document IDs are refused); the anonymous session behaviour is development-only.
5. **Single-worker production requirement** — in-memory locks, gates, rate limiters and the worker registry are process-local, so Render runs Gunicorn with `--workers 1`; additional workers would require shared coordination.
6. **Storage persistence depends on backend** — production uses the configured S3-compatible object store (`STORAGE_BACKEND=r2`, Filebase in production) with the Render disk as a disposable cache; `STORAGE_BACKEND=local` storage is ephemeral and is lost on restart/redeploy/sleep by design.
7. **Shipping hygiene** — preserved `.venv`/`node_modules`/`dist` must be excluded from any published repository/archive.

## Conclusion

No new security defect remains open in Phase B code. All findings are either PASS, intentional environment preservation, or documented deployment/model risks outside this local verification scope.
