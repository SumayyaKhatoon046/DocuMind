from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.errors import register_error_handlers
from app.security.body_limit import BodySizeLimitMiddleware


def _client():
    app = FastAPI()
    register_error_handlers(app)
    app.add_middleware(BodySizeLimitMiddleware, max_body_bytes=100)

    @app.post("/echo")
    async def echo(request: Request):
        return {"size": len(await request.body())}

    return TestClient(app)


def test_small_body_passes():
    assert _client().post("/echo", content=b"x" * 50).json() == {"size": 50}


def test_declared_size_too_big_is_rejected_up_front():
    r = _client().post("/echo", content=b"x" * 500)
    assert r.status_code == 413
    assert r.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"


def test_streamed_body_without_content_length_is_stopped_while_reading():
    chunks = iter([b"x" * 60, b"y" * 60])  # sent with chunked encoding: no Content-Length header
    r = _client().post("/echo", content=chunks)
    assert r.status_code == 413
    assert r.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"
