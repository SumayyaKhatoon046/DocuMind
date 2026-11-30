# Integration Test Report — Phase B

Date: 2026-11-30  
Scope: real HTTP API + real `google-genai` SDK + fake local Gemini server; real browser + real Vite dev server + real FastAPI backend.

## Summary

| Scenario | Result | Evidence |
|---|---|---|
| Live HTTP upload → background processing → chat with mocked Gemini | **PASS — 1/1** | `qa_logs/integration_mock_gemini_http.log` |
| Security/error assertions over the same live HTTP server | **PASS** | same log |
| Real browser upload → ready → chat → citations with mocked Gemini | **PASS — 1/1** | `qa_logs/final_e2e_playwright.log` |
| Uvicorn child-process output during HTTP integration | captured | `qa_logs/http_integration_uvicorn.log` |
| Backend/Vite logs during Playwright run | captured | `qa_logs/playwright_backend.log`, `qa_logs/playwright_vite.log` |

No real Gemini API call, real API key, or internet-backed model request was used.

## 1. Backend live HTTP integration

`backend/tests/test_http_integration.py` starts:

- a local `ThreadingHTTPServer` that returns Gemini-shaped embedding and generation responses;
- a real Uvicorn child process running `app.main:app` on `127.0.0.1`;
- an `httpx.Client` with `trust_env=False` for requests to that server.

The real installed `google-genai` SDK is used; it is redirected to the fake server with `GOOGLE_GEMINI_BASE_URL`. As an extra safety net, `HTTP_PROXY`/`HTTPS_PROXY` are pointed at a closed local port and `NO_PROXY` allows only loopback addresses. If the SDK ignored the base-URL variable, the request would fail locally rather than reach the real API.

Verified in sequence:

1. `GET /health` becomes 200.
2. Unknown route returns `404 NOT_FOUND`.
3. Missing session header returns `400 MISSING_SESSION_ID`.
4. CORS allows `http://localhost:5173` and does not add an allow-origin header for `http://evil.example`.
5. Oversized `/chat` body returns `413 PAYLOAD_TOO_LARGE`.
6. PDF upload returns 201; background processing reaches `ready` using fake embeddings.
7. `/chat` returns the mocked grounded answer and a source naming the uploaded file.
8. An internal “thought” part from the fake model is not leaked to the client.
9. Switching the fake server to HTTP 403 produces `502 AI_AUTH_FAILED` without the raw Gemini message or dummy key in the response.
10. The fake server received both embedding and generation requests.

Command:

```text
cd backend
.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider tests/test_http_integration.py
Exit code: 0
1 passed in 6.87s
```

This test is also included in the final 303-test backend regression.

## 2. Browser end-to-end integration

`frontend/e2e/documind.spec.js` with `frontend/playwright.config.js` starts its own fake Gemini server, backend, and Vite dev server. Playwright Chromium then performs the complete user flow described in `FRONTEND_TEST_REPORT.md`.

Command:

```text
cd frontend
npx playwright test --reporter=list
Exit code: 0
1 passed (12.5s)
```

## Known gaps

- The configured default `GEMINI_TEXT_MODEL` (`gemini-3.8-flash`) has not been tested against the real Gemini service.
- Render/Vercel live deployment, cold starts on the real platform, and real telemetry were not exercised.
- The in-process locks/rate limiters assume the single Uvicorn worker configured in `render.yaml`.

## Conclusion

The full application path works locally with a mocked Gemini backend: HTTP API, background ingestion, retrieval, answer generation, security boundaries, and browser UI are integrated successfully.
