"""Dependency reproducibility checks (no installation, no network)."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"

# Versions resolved and tested with requirements.txt on Python 3.11.
EXPECTED_CONSTRAINTS = {
    "argon2-cffi-bindings": "26.2.0",
    "anyio": "4.16.0",
    "cffi": "2.1.1",
    "cryptography": "50.0.2",
    "google-auth": "2.63.1",
    "h11": "0.16.0",
    "httpcore": "1.0.9",
    "httpcore2": "2.16.2",
    "httpx2": "2.16.2",
    "idna": "3.20",
    "lxml": "6.2.1",
    "pyasn1": "0.6.5",
    "pyasn1-modules": "0.4.2",
    "requests": "2.34.2",
    "starlette": "1.10.0",
    "truststore": "0.10.5",
    "urllib3": "2.8.0",
}


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_constraints_pin_the_tested_transitive_versions():
    text = _text(BACKEND / "constraints.txt")
    pins = dict(re.findall(r"^([A-Za-z0-9_.-]+)==([^\s#]+)$", text, flags=re.M))
    for name, version in EXPECTED_CONSTRAINTS.items():
        assert pins.get(name) == version, f"{name} must be pinned to {version}"
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        assert re.fullmatch(r"[A-Za-z0-9_.-]+==[^\s]+", line), f"not an exact pin: {line!r}"


def test_production_requirements_exclude_pytest_but_keep_httpx():
    text = _text(BACKEND / "requirements.txt")
    assert re.search(r"^pytest==", text, flags=re.M) is None
    assert re.search(r"^httpx==", text, flags=re.M) is not None


def test_starlette_is_a_direct_requirement_because_the_app_imports_it():
    text = _text(BACKEND / "requirements.txt")
    assert re.search(r"^starlette==1\.10\.0\b", text, flags=re.M) is not None


def test_requirements_comment_matches_the_render_python_version():
    text = _text(BACKEND / "requirements.txt")
    assert "3.11.11" in text
    assert "3.11.18" not in text


def test_dev_requirements_add_constraints_and_pytest():
    text = _text(BACKEND / "requirements-dev.txt")
    assert "-r requirements.txt" in text
    assert "-c constraints.txt" in text
    assert re.search(r"^pytest==9\.2\.0$", text, flags=re.M) is not None


def test_render_build_applies_constraints():
    render = _text(ROOT / "render.yaml")
    assert "pip install -r requirements.txt -c constraints.txt" in render
    assert "python scripts/migrate.py --apply" in render


def test_docs_explain_the_reproducible_install():
    deployment = _text(ROOT / "DEPLOYMENT.md")
    readme = _text(ROOT / "README.md")
    assert "constraints.txt" in deployment
    assert "requirements-dev.txt" in readme
    assert "constraints.txt" in readme
