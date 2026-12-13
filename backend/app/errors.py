"""Consistent JSON error shape and exception handlers for the DocuMind API."""
import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger("documind")


def error_body(code: str, message: str) -> dict[str, dict[str, str]]:
    """Build the single JSON error payload: {"error": {"code": ..., "message": ...}}."""
    return {"error": {"code": code, "message": message}}


class AppError(Exception):
    """Domain/API error carrying an HTTP status code, machine code, and safe message."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        reason: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.headers = headers
        # Optional stable, non-sensitive reason enum for internal audit events.
        # Never rendered to clients (error_body above is unchanged).
        self.reason = reason


def _http_code_and_message(exc: StarletteHTTPException) -> tuple[str, str]:
    if exc.status_code == 404:
        return "NOT_FOUND", "The requested resource was not found."
    if exc.status_code == 405:
        return "METHOD_NOT_ALLOWED", "Method not allowed."
    if exc.status_code == 413:
        detail = str(exc.detail) if exc.detail else "The request is too large."
        return "PAYLOAD_TOO_LARGE", detail
    detail = str(exc.detail) if exc.detail else "Request failed."
    return f"HTTP_{exc.status_code}", detail


def register_error_handlers(app: FastAPI) -> None:
    """Register uniform JSON error handlers without leaking stack traces or paths."""

    @app.exception_handler(AppError)
    async def handle_app_error(_: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=error_body(exc.code, exc.message),
            headers=exc.headers or None,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(_: Request, _exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content=error_body("VALIDATION_ERROR", "The request is invalid."),
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        code, message = _http_code_and_message(exc)
        return JSONResponse(status_code=exc.status_code, content=error_body(code, message))

    @app.exception_handler(Exception)
    async def handle_unexpected_error(_: Request, _exc: Exception) -> JSONResponse:
        logger.exception("Unhandled server error")
        return JSONResponse(
            status_code=500,
            content=error_body("INTERNAL_ERROR", "Something went wrong on the server."),
            # Starlette handles this outside the user middleware stack, so the normal
            # no-store middleware never sees it. An unhandled error must never be cached.
            headers={"Cache-Control": "no-store"},
        )
