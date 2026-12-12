"""Live HTTP integration: real app, real SDK, fake Gemini server. No internet, no real key.

Uvicorn runs the application in a child process on 127.0.0.1. The google-genai SDK talks to a
local fake server through GOOGLE_GEMINI_BASE_URL; HTTP(S)_PROXY points external traffic at a
closed local port so a misconfigured SDK fails fast instead of calling the real Gemini API.
"""
import json
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx

from tests.helpers import DOCX_MIME, LOREM, PDF_MIME, make_docx, make_pdf

PDF = make_pdf([LOREM])
DOCX = make_docx(["Gamma handbook: the office opens at nine in the morning. " * 3])
FALLBACK_ANSWER = "I couldn't find this information in your uploaded documents."
GOOD_KEY = "k" * 48


class FakeGemini:
    """A tiny local stand-in that speaks the shapes the SDK expects."""

    def __init__(self):
        self.mode = "ok"
        self.requests = []
        self._lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, status, obj):
                data = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                length = int(self.headers.get("content-length", 0))
                body = json.loads(self.rfile.read(length) or b"{}")
                with outer._lock:
                    outer.requests.append((self.path, body))
                    mode = outer.mode
                if mode == "403":
                    return self._send(
                        403, {"error": {"code": 403, "message": "SECRET-RAW-MESSAGE", "status": "X"}}
                    )
                if "mbed" in self.path:
                    count = len(body.get("requests", [1]))
                    return self._send(
                        200, {"embeddings": [{"values": [0.1, 0.2, 0.3, 0.4]} for _ in range(count)]}
                    )
                answer = FALLBACK_ANSWER if mode == "fallback" else "Employees get 25 days."
                parts = [{"text": "private thoughts", "thought": True}, {"text": answer}]
                return self._send(
                    200,
                    {"candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}]},
                )

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_wait_until_retries_connection_errors():
    attempts = []

    def predicate():
        attempts.append(1)
        if len(attempts) < 3:
            raise httpx.ConnectError("server not listening yet")
        return True

    assert _wait_until(predicate, timeout=1.0, interval=0.01) is True
    assert len(attempts) == 3


def _wait_until(predicate, timeout=30.0, interval=0.1):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = predicate()
        except httpx.ConnectError as exc:
            # The server has not bound its port yet: keep polling instead of failing the test.
            last = str(exc)
        else:
            if last:
                return last
        time.sleep(interval)
    raise AssertionError(f"condition was not met within {timeout}s; last value: {last!r}")


def test_live_http_upload_and_chat_with_mocked_gemini(tmp_path):
    fake = FakeGemini()
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env.update(
        {
            "STORAGE_DIR": str(tmp_path),
            "ALLOWED_ORIGINS": "http://localhost:5173",
            "APP_ENV": "development",
            "INDEX_SIGNING_KEY": GOOD_KEY,
            "GOOGLE_API_KEY": "test-key-not-real",
            # Hermetic: never inherit a real database from the shell or backend/.env.
            "DATABASE_URL": "",
            "DATABASE_URL_DIRECT": "",
            "GOOGLE_GEMINI_BASE_URL": fake.url,
            "EMBEDDING_DIMENSIONS": "4",
            "GEMINI_TEXT_MODEL": "text-model-x",
            "GENERATION_TIMEOUT_SECONDS": "10",
            "QUERY_EMBEDDING_TIMEOUT_SECONDS": "10",
            "QUERY_EMBEDDING_MAX_RETRIES": "0",
        }
    )
    # Safety net: external HTTPS/HTTP must not reach the real Gemini API.
    env["HTTP_PROXY"] = env["HTTPS_PROXY"] = "http://127.0.0.1:9"
    env["http_proxy"] = env["https_proxy"] = "http://127.0.0.1:9"
    env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost"

    # Logs go to the per-test tmp dir: this test must not write into the repo tree
    # (which made parallel/CI runs dirty and could collide between workers).
    log_path = tmp_path / "http_integration_uvicorn.log"
    try:
        with log_path.open("w", encoding="utf-8") as server_log:
            proc = subprocess.Popen(
                [
                    sys.executable, "-m", "uvicorn", "app.main:app",
                    "--host", "127.0.0.1", "--port", str(port), "--workers", "1",
                ],
                env=env,
                stdout=server_log,
                stderr=subprocess.STDOUT,
                cwd=str(Path(__file__).resolve().parents[1]),
            )
            try:
                # Backend generation may take up to GENERATION_TIMEOUT_SECONDS (10s here);
                # the client must not give up before the server can answer under load.
                with httpx.Client(timeout=30.0, trust_env=False) as client:
                    _wait_until(lambda: client.get(f"{base}/health").status_code == 200)

                    # --- security: uniform errors, session guard, CORS and body limit ---
                    r = client.get(f"{base}/nope")
                    assert r.status_code == 404 and r.json()["error"]["code"] == "NOT_FOUND"
                    r = client.get(f"{base}/documents")
                    assert r.status_code == 400 and r.json()["error"]["code"] == "MISSING_SESSION_ID"
                    r = client.get(f"{base}/health", headers={"Origin": "http://localhost:5173"})
                    assert r.headers.get("access-control-allow-origin") == "http://localhost:5173"
                    r = client.get(f"{base}/health", headers={"Origin": "http://evil.example"})
                    assert "access-control-allow-origin" not in r.headers

                    sid = str(uuid.uuid4())
                    h = {"X-Session-ID": sid}
                    r = client.post(f"{base}/chat", headers=h, json={"question": "x" * 20000})
                    assert r.status_code == 413 and r.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"

                    # --- upload both file types, background processing, then chat (real HTTP) ---
                    r = client.post(
                        f"{base}/documents/upload",
                        headers=h,
                        files=[
                            ("files", ("policy.pdf", PDF, PDF_MIME)),
                            ("files", ("handbook.docx", DOCX, DOCX_MIME)),
                        ],
                    )
                    assert r.status_code == 201, r.text
                    created = r.json()["documents"]
                    assert {d["filename"] for d in created} == {"policy.pdf", "handbook.docx"}
                    pdf_id = next(d["document_id"] for d in created if d["filename"] == "policy.pdf")
                    docx_id = next(d["document_id"] for d in created if d["filename"] == "handbook.docx")

                    def ready():
                        docs = client.get(f"{base}/documents", headers=h).json()["documents"]
                        if len(docs) != 2:
                            return None
                        failed = next((d for d in docs if d["status"] == "failed"), None)
                        if failed:
                            raise AssertionError(f"document failed: {failed}")
                        return all(d["status"] == "ready" for d in docs)

                    assert _wait_until(ready)

                    r = client.post(f"{base}/chat", headers=h, json={"question": "How much leave?"})
                    assert r.status_code == 200, r.text
                    answer = r.json()
                    assert answer["answer"] == "Employees get 25 days."
                    sources = answer["sources"]
                    assert any(s["document_id"] == pdf_id and s["page"] == 1 for s in sources)
                    assert any(
                        s["document_id"] == docx_id and s["page"] is None
                        and s["section"] == "Paragraph 1" and s["snippet"]
                        for s in sources
                    )
                    assert "private thoughts" not in r.text

                    # The exact fallback sentence, with no sources, when the model says "not found".
                    fake.mode = "fallback"
                    r = client.post(f"{base}/chat", headers=h, json={"question": "Anything else?"})
                    assert r.status_code == 200, r.text
                    assert r.json() == {"answer": FALLBACK_ANSWER, "sources": []}

                    # Delete one document: it disappears from the list and can no longer be cited.
                    fake.mode = "ok"
                    r = client.delete(f"{base}/documents/{docx_id}", headers=h)
                    assert r.status_code == 200 and r.json()["deleted"] is True, r.text
                    listed = client.get(f"{base}/documents", headers=h).json()["documents"]
                    assert [d["document_id"] for d in listed] == [pdf_id]
                    r = client.post(f"{base}/chat", headers=h, json={"question": "How much leave?"})
                    assert r.status_code == 200, r.text
                    assert all(s["document_id"] == pdf_id for s in r.json()["sources"])

                    # A Gemini error stays clean: no raw SDK message reaches the client.
                    fake.mode = "403"
                    r = client.post(f"{base}/chat", headers=h, json={"question": "again?"})
                    assert r.status_code == 502 and r.json()["error"]["code"] == "AI_AUTH_FAILED"
                    assert "SECRET-RAW-MESSAGE" not in r.text and "test-key-not-real" not in r.text

                    with fake._lock:
                        paths = [path for path, _ in fake.requests]
                    assert any("mbed" in p for p in paths), paths
                    assert any("generateContent" in p for p in paths), paths
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=10)
    finally:
        fake.httpd.shutdown()
