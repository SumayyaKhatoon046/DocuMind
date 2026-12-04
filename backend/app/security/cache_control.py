"""Never let a browser or shared cache store sensitive API responses.

Auth responses carry access tokens and set cookies; document lists and chat answers are
private to one user. `Cache-Control: no-store` is the standard way to say "do not keep this".

Health endpoints are intentionally excluded: they contain no user data and a short-lived
cached answer is useful while a free instance wakes up.
"""
from starlette.middleware.base import BaseHTTPMiddleware

# Prefixes that cover every route mounted under them (e.g. /documents/{id}/status).
_SENSITIVE_PREFIXES = ("/auth", "/documents")
# Exact paths that are sensitive but do not need a whole prefix.
_SENSITIVE_EXACT = frozenset({"/chat"})


def is_sensitive_path(path: str) -> bool:
    """True for auth, document and chat paths, including their sub-paths."""
    if path in _SENSITIVE_EXACT:
        return True
    for prefix in _SENSITIVE_PREFIXES:
        if path == prefix or path.startswith(prefix + "/"):
            return True
    return False


class NoStoreMiddleware(BaseHTTPMiddleware):
    """Add `Cache-Control: no-store` to sensitive responses (success and error)."""

    async def dispatch(self, request, call_next):
        response = await call_next(request)
        if is_sensitive_path(request.url.path):
            response.headers["Cache-Control"] = "no-store"
        return response
