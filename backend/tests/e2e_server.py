"""Test-only ASGI entrypoint for the hermetic Playwright E2E run.

Guarantee: ``backend/.env`` is never opened by this process.

1. A process-wide audit hook is installed BEFORE any application module is
   imported. It rejects any open of the exact backend/.env path, whether the path
   is relative or absolute. Audit hooks cannot be removed.
2. The pydantic-settings dotenv source is disabled before the first Settings
   instance exists, so the guard is a backstop rather than the only defence.

Production configuration (``app.main:app``) is unchanged.

The only addition is an in-memory email capture for this local test process: the
console sender records the token it was handed so the Playwright spec can finish a
verification or reset flow. The capture endpoint exists *only* in this test module;
production never imports it and therefore never registers the route.
"""
import os
import sys
from pathlib import Path

_BACKEND_DIR = Path(__file__).resolve().parent.parent
_ENV_FILE = os.path.normcase(os.path.abspath(_BACKEND_DIR / ".env"))


def _guard(event: str, args: tuple) -> None:
    if event != "open" or not args or isinstance(args[0], int):
        return
    try:
        target = os.fsdecode(args[0])
    except (TypeError, ValueError):
        return
    if os.path.basename(target) != ".env":
        return
    if os.path.normcase(os.path.abspath(target)) == _ENV_FILE:
        raise RuntimeError(
            "backend/.env must not be opened during the hermetic E2E run"
        )


sys.addaudithook(_guard)

from app.config import Settings  # noqa: E402  (guard must be active first)

# No Settings instance exists yet: app.main below creates the app at import time.
Settings.model_config["env_file"] = None

from fastapi import HTTPException  # noqa: E402

from app.auth.email import ConsoleEmailSender  # noqa: E402

# Import the production app, then replace the sender factory in that module only. The
# lifespan resolves ``build_email_sender`` from its own module globals, so this swap is
# picked up before the first request. ``app.main`` itself is not modified on disk.
import app.main as _app_main  # noqa: E402

_TOKENS: dict[tuple[str, str], str] = {}


class _CapturingConsoleSender(ConsoleEmailSender):
    """Console sender that records tokens for the local E2E process only."""

    def send_verification(self, email: str, token: str, settings) -> bool:
        _TOKENS[("verification", email.strip().lower())] = token
        # Keep the production default (no raw token in logs) in force.
        return super().send_verification(email, token, settings)

    def send_password_reset(self, email: str, token: str, settings) -> bool:
        _TOKENS[("password_reset", email.strip().lower())] = token
        return super().send_password_reset(email, token, settings)


_CAPTURE = _CapturingConsoleSender()
_app_main.build_email_sender = lambda _settings: _CAPTURE  # type: ignore[assignment]

app = _app_main.app


@app.get("/__e2e__/email-token", include_in_schema=False)
def _e2e_email_token(kind: str, email: str) -> dict[str, str]:
    """Test-only lookup used by the Playwright spec; never present in production."""
    if kind not in {"verification", "password_reset"}:
        raise HTTPException(status_code=400, detail="Unknown email token kind.")
    token = _TOKENS.get((kind, email.strip().lower()))
    if token is None:
        raise HTTPException(status_code=404, detail="No captured token.")
    return {"token": token}
