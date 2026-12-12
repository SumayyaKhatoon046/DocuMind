"""Task 1: the pytest process can never consult backend/.env."""
import pytest

from app.config import Settings
from tests.conftest import _BACKEND_ENV


def test_dotenv_source_is_disabled_before_any_settings_instance():
    assert Settings.model_config.get("env_file") is None


def test_backend_env_open_is_blocked_without_reading():
    # The audit hook raises BEFORE the file is opened. Never read the handle.
    try:
        handle = open(_BACKEND_ENV, "rb")
    except RuntimeError as exc:
        assert "backend/.env must not be opened" in str(exc)
    else:  # pragma: no cover - only if the guard regresses
        handle.close()
        pytest.fail("the backend/.env guard did not block the open")


def test_other_legitimate_files_remain_accessible():
    example = _BACKEND_ENV.with_name(".env.example")
    assert example.exists()
    assert example.read_bytes(), ".env.example is a normal test fixture and stays readable"


def test_app_fixture_runs_with_dotenv_disabled(make_api):
    client = make_api()
    assert client is not None
