# Security Audit — Phase B

Date: 2026-11-30  
Method: automated dependency auditing, project preflight, backend security tests, live mocked-Gemini HTTP checks, and browser smoke testing. No real Gemini key or live deployment was used.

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
- **Prompt/document isolation:** retrieved text is labelled untrusted inside random-token delimiters; only the caller's session and `ready` documents are searched.
- **CORS and limits:** exact configured origins only; per-session and shared rate limits; separate small `/chat` body limit.
- **Production mode:** startup fails fast on missing/placeholder secrets and bad origins; bracketed IPv6 localhost is now handled correctly; docs are hidden.

## Residual risks / accepted limitations

1. **Live deployment not verified** — Render/Vercel configuration was inspected but not exercised.
2. **Real Gemini model not verified** — `GEMINI_TEXT_MODEL` was deliberately not changed; its default remains untested against the live API.
3. **Prompt injection cannot be eliminated** — controls reduce but do not remove document-borne instructions.
4. **Session ID is not authentication** — anyone holding a session ID can access that session's data.
5. **Single-process assumption** — in-memory locks and rate limiters require the configured single Uvicorn worker.
6. **Ephemeral free-tier storage** — data disappears on restart/redeploy/sleep by design.
7. **Shipping hygiene** — preserved `.venv`/`node_modules`/`dist` must be excluded from any published repository/archive.

## Conclusion

No new security defect remains open in Phase B code. All findings are either PASS, intentional environment preservation, or documented deployment/model risks outside this local verification scope.
