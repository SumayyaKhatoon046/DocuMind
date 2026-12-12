"""Guards for the test-only E2E token capture and the neutral signup contract.

The Playwright harness needs the verification/reset token without a public disclosure path.
Those tokens are captured only inside ``tests/e2e_server.py``. These tests make sure the
production app never grows that route, and that the public signup response schema stays
token-free.
"""
import inspect
from pathlib import Path

from app.api import auth as auth_api
from app.main import app


def test_production_app_registers_no_e2e_capture_route():
    paths = {getattr(route, "path", "") for route in app.routes}
    assert not [path for path in paths if path.startswith("/__e2e__")]


def test_signup_route_and_response_schema_expose_no_token_or_session():
    source = inspect.getsource(auth_api.signup)
    for forbidden in ("verification_token", "access_token", "session_id"):
        assert forbidden not in source

    schema = app.openapi()
    properties = schema["components"]["schemas"]["SignupResponse"]["properties"]
    assert set(properties) == {"message", "verification_required"}


def test_capture_path_is_confined_to_the_test_entrypoint():
    app_dir = Path(__file__).resolve().parents[1] / "app"
    offenders = [
        path.relative_to(app_dir).as_posix()
        for path in app_dir.rglob("*.py")
        if "__e2e__" in path.read_text(encoding="utf-8")
    ]
    assert offenders == []

    entrypoint = (Path(__file__).with_name("e2e_server.py")).read_text(encoding="utf-8")
    assert "sys.addaudithook" in entrypoint
    assert "/__e2e__/email-token" in entrypoint
    assert "send_verification" in entrypoint
    assert "send_password_reset" in entrypoint
