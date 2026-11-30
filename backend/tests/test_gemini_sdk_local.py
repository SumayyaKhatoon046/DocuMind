"""Runs the REAL google-genai SDK against a tiny fake Gemini server on localhost.

Why: the other tests replace the SDK completely, so they cannot catch a wrong argument name or
a wrong assumption about how the SDK reports errors and timeouts. Here the real SDK builds real
HTTP requests and parses real-shaped JSON responses; only the server on the other end is fake.
No internet and no API key are used. The SDK is pointed at the fake server with its
GOOGLE_GEMINI_BASE_URL environment variable; if an SDK version ignores that variable the
tests are skipped instead of risking a call to the real Gemini endpoint.
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytest.importorskip("google.genai")

from app.errors import AppError  # noqa: E402
from app.rag import embeddings, generation  # noqa: E402

CHUNKS = [{"filename": "a.pdf", "page": 3, "text": "Paid leave is 25 days."}]


class _Server:
    def __init__(self):
        self.mode = "ok"
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, obj):
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
                outer.requests.append((self.path, body))
                mode = outer.mode
                if mode in ("429", "503", "404", "403"):
                    return self._send(int(mode), {"error": {"code": int(mode), "message": "SECRET-RAW-MESSAGE", "status": "X"}})
                if mode == "slow":
                    threading.Event().wait(2)  # not time.sleep: other tests patch that
                if "mbed" in self.path:
                    n = len(body.get("requests", [1]))
                    return self._send(200, {"embeddings": [{"values": [0.1, 0.2, 0.3, 0.4]} for _ in range(n)]})
                if mode == "blocked":
                    return self._send(200, {"promptFeedback": {"blockReason": "SAFETY"}})
                parts = [{"text": "private thoughts", "thought": True}, {"text": "Employees get 25 days."}]
                self._send(200, {"candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}]})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"


@pytest.fixture
def gemini(make_client, monkeypatch):
    server = _Server()
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", server.url)
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key-not-real")
    monkeypatch.setenv("EMBEDDING_DIMENSIONS", "4")
    monkeypatch.setenv("GEMINI_TEXT_MODEL", "text-model-x")
    monkeypatch.setenv("GENERATION_TIMEOUT_SECONDS", "0.5")
    monkeypatch.setenv("QUERY_EMBEDDING_TIMEOUT_SECONDS", "0.5")
    monkeypatch.setenv("QUERY_EMBEDDING_MAX_RETRIES", "0")
    make_client()
    monkeypatch.setattr(generation.time, "sleep", lambda s: None)  # skip the 1 s pause before the retry
    # Safety net: if the SDK ignores the base-URL variable, skip rather than call the real API.
    server.mode = "ok"
    try:
        generation._call_gemini_text("ping")
    except Exception:
        pass
    if not server.requests:
        server.httpd.shutdown()
        pytest.skip("this google-genai version ignores GOOGLE_GEMINI_BASE_URL")
    server.requests.clear()
    yield server
    server.httpd.shutdown()


def test_real_sdk_request_and_response(gemini):
    assert generation.generate_answer("How much leave?", CHUNKS) == "Employees get 25 days."  # thought part dropped
    path, body = gemini.requests[0]
    assert path.endswith("/models/text-model-x:generateContent")
    assert body["generationConfig"]["maxOutputTokens"] == 2048
    assert body["systemInstruction"]["parts"][0]["text"] == generation.SYSTEM_INSTRUCTION
    assert "Paid leave is 25 days." in body["contents"][0]["parts"][0]["text"]


@pytest.mark.parametrize("mode,code,http,calls", [
    ("429", "AI_RATE_LIMITED", 429, 2),      # retried once
    ("503", "AI_SERVICE_ERROR", 502, 2),     # retried once
    ("404", "AI_MODEL_NOT_FOUND", 502, 1),
    ("403", "AI_AUTH_FAILED", 502, 1),
    ("blocked", "AI_RESPONSE_BLOCKED", 422, 1),
])
def test_real_sdk_errors_are_mapped(gemini, mode, code, http, calls):
    gemini.mode = mode
    with pytest.raises(AppError) as e:
        generation.generate_answer("q", CHUNKS)
    assert (e.value.code, e.value.status_code) == (code, http)
    assert len(gemini.requests) == calls
    assert "SECRET-RAW-MESSAGE" not in e.value.message and "test-key-not-real" not in e.value.message


def test_real_sdk_timeout_is_reported_and_not_retried(gemini):
    gemini.mode = "slow"
    with pytest.raises(AppError) as e:
        generation.generate_answer("q", CHUNKS)
    assert (e.value.code, e.value.status_code) == ("AI_TIMEOUT", 504)
    assert len(gemini.requests) == 1


def test_real_sdk_query_embedding_request(gemini):
    vector = embeddings.embed_query("hello?")
    assert vector.shape == (1, 4)
    path, body = gemini.requests[0]
    request = body["requests"][0]
    assert request["taskType"] == "RETRIEVAL_QUERY" and request["outputDimensionality"] == 4
    assert request["model"].endswith("gemini-embedding-001")
