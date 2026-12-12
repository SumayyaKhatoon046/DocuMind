"""Refuse oversized request bodies while they are being received.

Why this exists: the web framework reads the WHOLE multipart upload (and spools it to a
temp file) before our endpoint code runs. Without this guard, someone could send gigabytes
and we would only notice afterwards. Here we stop at `max_body_bytes`:
  * if the Content-Length header already says it is too big -> reject immediately;
  * otherwise count the bytes as they arrive and abort when the limit is passed.
"""
import json

from fastapi.exceptions import HTTPException

from app.errors import error_body
from app.security.cache_control import is_sensitive_path

_MESSAGE = "The upload is too large."
_SMALL_MESSAGE = "The request is too large."


class BodyTooLarge(HTTPException):
    """Raised from inside the request stream; the normal error handlers turn it into a 413."""

    def __init__(self, message: str = _MESSAGE) -> None:
        super().__init__(status_code=413, detail=message)


class BodySizeLimitMiddleware:
    """`path_limits` (Phase 3) maps an exact URL path to its own, smaller limit, e.g.
    {"/chat": 50_000}. `prefix_limits` applies a smaller limit to any path matching a prefix
    (e.g. {"/auth/": 16_384}). Every other path keeps `max_body_bytes`."""

    def __init__(
        self,
        app,
        max_body_bytes: int,
        path_limits: dict[str, int] | None = None,
        prefix_limits: dict[str, int] | None = None,
    ):
        self.app = app
        self.max_body_bytes = max_body_bytes
        self.path_limits = path_limits or {}
        self.prefix_limits = prefix_limits or {}

    def _limit_for(self, path: str) -> int:
        if path in self.path_limits:
            return self.path_limits[path]
        for prefix, limit in self.prefix_limits.items():
            if path == prefix.rstrip("/") or path.startswith(prefix):
                return limit
        return self.max_body_bytes

    async def _reject(self, send, message: str = _MESSAGE, *, sensitive: bool = False) -> None:
        body = json.dumps(error_body("PAYLOAD_TOO_LARGE", message)).encode()
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
        ]
        if sensitive:
            headers.append((b"cache-control", b"no-store"))
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": headers,
            }
        )
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        limit = self._limit_for(path)
        too_large_text = _SMALL_MESSAGE if limit != self.max_body_bytes else _MESSAGE

        declared = dict(scope["headers"]).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > limit:
            await self._reject(send, too_large_text, sensitive=is_sensitive_path(path))
            return

        received = 0

        async def counting_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise BodyTooLarge(too_large_text)
            return message

        await self.app(scope, counting_receive, send)
