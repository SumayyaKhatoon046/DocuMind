"""Pre-release safety check for DocuMind (Phase 5). Uses ONLY the Python standard library.

Run it from the project folder (the one that contains backend/ and frontend/):
    python scripts\\preflight.py            (Windows CMD)

It reads files only; it changes nothing and needs no internet or packages. It checks the
things that most often go wrong when deploying:
  * no secrets or tracked .env files (a leaked key in a ZIP or Git repo is an incident)
  * no junk folders (node_modules, venv, __pycache__, dist, .git) tracked by Git
  * no hardcoded localhost in the frontend (except the development-only fallback)
  * CORS reads ALLOWED_ORIGINS and never uses "*"
  * render.yaml: 0.0.0.0, $PORT, /ready health check, NO migrations in build/start
    (migrations are a separate operator-approved CLI step), full Python version,
    proxy-safe upload limits and secrets that are not stored in the file
  * frontend/vercel.ts: exactly one Vercel config, RENDER_BACKEND_URL based, SPA fallback last
  * .python-version exists, is a full version, and matches render.yaml
Exit code 0 = all checks passed, 1 = at least one problem.
"""
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JUNK_DIRS = {"node_modules", ".git", ".venv", "venv", "__pycache__", "dist", ".pytest_cache", ".ruff_cache", ".mypy_cache", "test-results", "playwright-report", "qa_logs"}
SKIP_DIRS = JUNK_DIRS
TEXT_SUFFIXES = {".py", ".js", ".jsx", ".mjs", ".json", ".md", ".yaml", ".yml", ".txt", ".html", ".css", ".example", ".toml", ""}

problems: list[str] = []
passed: list[str] = []


def check(ok: bool, ok_text: str, bad_text: str) -> None:
    (passed if ok else problems).append(ok_text if ok else bad_text)


def all_files():
    """Yield project files, pruning local tool/cache folders instead of walking them."""
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [name for name in dirnames if name not in SKIP_DIRS]
        for name in filenames:
            yield Path(dirpath) / name


def git_tracked_files() -> list[str] | None:
    """Files Git would ship. None means Git is unavailable (use a filesystem fallback)."""
    try:
        result = subprocess.run(
            ["git", "-C", str(ROOT), "ls-files", "-z"],
            check=True,
            capture_output=True,
            text=True,
        )
        return [item for item in result.stdout.split("\0") if item]
    except (OSError, subprocess.SubprocessError):
        return None


def junk_dirs_on_disk() -> list[str]:
    found = set()

    def walk(path: Path, parts: tuple[str, ...]) -> None:
        try:
            children = list(path.iterdir())
        except OSError:
            return
        for child in children:
            if child.name in JUNK_DIRS:
                found.add("/".join(parts + (child.name,)))
            elif child.is_dir() and child.name not in SKIP_DIRS:
                walk(child, parts + (child.name,))

    walk(ROOT, ())
    return sorted(found)


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def render_value(name: str, render_text: str) -> str | None:
    match = re.search(rf"key:\s*{re.escape(name)}\s*\n\s*value:\s*\"?([^\"\n]+)\"?", render_text)
    return match.group(1).strip() if match else None


tracked = git_tracked_files()

# 1. Junk folders and .env files that must not be shipped ---------------------------------
if tracked is not None:
    junk = sorted({path for path in tracked if set(Path(path).parts) & JUNK_DIRS})
    check(not junk, "No node_modules / venv / __pycache__ / dist / .git files are tracked by Git", f"Remove these tracked junk files before shipping: {junk[:20]}")
else:
    junk = junk_dirs_on_disk()
    check(not junk, "No node_modules / venv / __pycache__ / dist / .git folders", f"Remove these folders before shipping: {junk}")

if tracked is not None:
    env_files = sorted(
        path
        for path in tracked
        if Path(path).name == ".env"
        or (Path(path).name.startswith(".env.") and Path(path).name != ".env.example")
        or Path(path).suffix == ".env"
    )
else:
    env_files = sorted(
        rel(path)
        for path in all_files()
        if path.name == ".env"
        or (path.name.startswith(".env.") and path.name != ".env.example")
        or path.suffix == ".env"
    )
check(not env_files, "No .env files would be shipped", f"Real .env files found (never ship them): {env_files}")

# 2. Secrets ------------------------------------------------------------------------------
KEY_SHAPES = [
    (re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), "Google API key"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"), "secret key (sk-...)"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "private key"),
]
ASSIGNED = re.compile(r"\b(GOOGLE_API_KEY|GEMINI_API_KEY|INDEX_SIGNING_KEY)\s*[=:]\s*['\"]?([A-Za-z0-9_\-]{8,})")
leaks = []
for path in all_files():
    if path.suffix not in TEXT_SUFFIXES or path.name == "package-lock.json":
        continue
    # Never read a real .env file: it contains live credentials and is checked by name above.
    if path.name == ".env" or (path.name.startswith(".env.") and path.name != ".env.example"):
        continue
    text = read(path)
    for pattern, label in KEY_SHAPES:
        if pattern.search(text):
            leaks.append(f"{rel(path)}: looks like a {label}")
    for match in ASSIGNED.finditer(text):
        value = match.group(2)
        # Placeholders and empty values are fine. Anything else (when in a non-test file) is not.
        # The one exact exception is the hermetic dummy signing key CI sets for the
        # test suite (.github/workflows/ci.yml): it is not a production secret, and
        # any OTHER value in that file is still flagged.
        harmless = (
            value.startswith(("REPLACE_", "<", "$", "your", "..."))
            or value in {"", "''", '""', "ci-test-signing-key-not-a-production-secret-0123456789"}
        )
        if not harmless and "tests/" not in rel(path):
            leaks.append(f"{rel(path)}: {match.group(1)} is set to a real-looking value")
check(not leaks, "No keys or secrets found in project files", "Possible secrets: " + "; ".join(leaks))

# 3. Frontend has no hardcoded localhost (the DEV-only fallback is allowed) ---------------
local_refs = []
for path in (ROOT / "frontend" / "src").rglob("*"):
    if path.suffix in {".js", ".jsx"}:
        for number, line in enumerate(read(path).splitlines(), 1):
            if re.search(r"localhost|127\.0\.0\.1", line) and not line.lstrip().startswith("//") and "import.meta.env.DEV" not in line:
                local_refs.append(f"{rel(path)}:{number}")
check(not local_refs, "Frontend has no hardcoded localhost (only the dev fallback)", f"Hardcoded localhost in: {local_refs}")

frontend_env = read(ROOT / "frontend" / ".env.example")
names = re.findall(r"^([A-Z_][A-Z0-9_]*)=", frontend_env, flags=re.M)
check(names and all(name.startswith("VITE_") for name in names), "frontend/.env.example has only VITE_ variables", f"Unexpected variables in frontend/.env.example: {names}")
check("vercel.ts" in frontend_env and "RENDER_BACKEND_URL" in frontend_env, "frontend/.env.example documents vercel.ts and RENDER_BACKEND_URL", "frontend/.env.example must explain the vercel.ts + RENDER_BACKEND_URL routing")

# 4. CORS reads the environment and never uses a wildcard ---------------------------------
main_py = read(ROOT / "backend" / "app" / "main.py")
check("allow_origins=settings.origins_list" in main_py, "CORS origins come from ALLOWED_ORIGINS (settings.origins_list)", "main.py does not take CORS origins from settings.origins_list")
check(not re.search(r"allow_origins\s*=\s*\[\s*['\"]\*", main_py), "No wildcard CORS", 'main.py allows origin "*"')

# 5. render.yaml and .python-version ------------------------------------------------------
render = read(ROOT / "render.yaml")
start = re.search(r"^\s*startCommand:\s*(.+)$", render, flags=re.M)
start_cmd = start.group(1) if start else ""
check("0.0.0.0" in start_cmd and "$PORT" in start_cmd, "Start command binds 0.0.0.0 and $PORT", f"render.yaml startCommand must use --host 0.0.0.0 --port $PORT (found: {start_cmd!r})")
check("--workers 1" in start_cmd, "Start command uses exactly one worker", "render.yaml startCommand should contain --workers 1")
check("gunicorn app.main:app" in start_cmd and "uvicorn.workers.UvicornWorker" in start_cmd, "Start command uses Gunicorn with Uvicorn workers", "render.yaml startCommand should run Gunicorn with uvicorn.workers.UvicornWorker")
build = re.search(r"^\s*buildCommand:\s*(.+)$", render, flags=re.M)
build_cmd = build.group(1) if build else ""
check("pip install -r requirements.txt" in build_cmd and "migrate.py" not in build_cmd and "migrate.py" not in start_cmd, "Build command installs dependencies and never applies migrations", "render.yaml build/start commands must not run migrations; applying them is a separate operator-approved scripts/migrate.py step")
for migration in ("001_auth.sql", "002_documents.sql", "003_mfa.sql", "004_mfa_recovery_codes.sql"):
    check((ROOT / "backend" / "migrations" / migration).is_file(), f"required migration {migration} exists", f"required migration backend/migrations/{migration} is missing")
check(re.search(r"healthCheckPath:\s*/ready\b", render) is not None, "Render health check path is /ready", "render.yaml needs healthCheckPath: /ready (the database-aware readiness probe)")
yaml_version = re.search(r'key:\s*PYTHON_VERSION\s*\n\s*value:\s*"?(\d+\.\d+\.\d+)"?', render)
check(yaml_version is not None, "render.yaml sets a full PYTHON_VERSION", "render.yaml needs PYTHON_VERSION as a FULL version like 3.11.11")

expected_values = {
    "APP_ENV": "production",
    "STORAGE_BACKEND": "r2",
    "STORAGE_DIR": "/tmp/documind",
    "REFRESH_COOKIE_PATH": "/api/auth",
    "MAX_FILE_SIZE_MB": "4",
    "MAX_FILES_PER_UPLOAD": "1",
    "AUTH_GLOBAL_RATE_LIMIT_PER_MINUTE": "300",
    "FORWARDED_ALLOW_IPS": "127.0.0.1",
}
for name, expected in expected_values.items():
    actual = render_value(name, render)
    check(actual == expected, f"render.yaml sets {name}={expected}", f"render.yaml must set {name} to {expected} (found {actual!r})")

secret_names = (
    "DATABASE_URL",
    "DATABASE_URL_DIRECT",
    "JWT_SECRET",
    "INDEX_SIGNING_KEY",
    "GOOGLE_API_KEY",
    "ALLOWED_ORIGINS",
    "EMAIL_PROVIDER",
    "RESEND_API_KEY",
    "EMAIL_FROM",
    "EMAIL_VERIFICATION_BASE_URL",
    "PASSWORD_RESET_BASE_URL",
)
for name in secret_names:
    declared = re.search(rf"key:\s*{name}\s*\n\s*sync:\s*false\b", render) is not None
    check(declared, f"render.yaml declares {name} with sync: false (set in the dashboard)", f"render.yaml must declare {name} with 'sync: false' and no committed value")

pv_file = ROOT / ".python-version"
pv = read(pv_file).strip() if pv_file.exists() else ""
check(re.fullmatch(r"\d+\.\d+\.\d+", pv) is not None, f".python-version is a full version ({pv})", ".python-version is missing or not a full version like 3.11.11")
check(yaml_version is not None and pv == yaml_version.group(1), ".python-version matches render.yaml", "Python version in .python-version and render.yaml differ")
check(pv.startswith("3.11."), "Python is 3.11.x", f"Project targets Python 3.11 but the version is {pv!r}")

# 6. Backend dependencies needed by the Render start command ------------------------------
requirements = read(ROOT / "backend" / "requirements.txt")
check(re.search(r"^gunicorn==", requirements, flags=re.M) is not None, "requirements.txt includes gunicorn", "requirements.txt must include gunicorn for the Render start command")
check(re.search(r"^psycopg\[binary\]==", requirements, flags=re.M) is not None, "requirements.txt includes psycopg[binary]", "requirements.txt must include psycopg[binary]")
check(re.search(r"^psycopg-pool==", requirements, flags=re.M) is not None, "requirements.txt includes psycopg-pool", "requirements.txt must include psycopg-pool")

constraints_path = ROOT / "backend" / "constraints.txt"
constraints = read(constraints_path) if constraints_path.exists() else ""
constraint_pins = dict(re.findall(r"^([A-Za-z0-9_.-]+)==([^\s#]+)$", constraints, flags=re.M))
required_constraints = {
    "argon2-cffi-bindings": "26.2.0",
    "cffi": "2.1.1",
    "cryptography": "50.0.2",
    "google-auth": "2.63.1",
    "httpcore2": "2.16.2",
    "httpx2": "2.16.2",
    "lxml": "6.2.1",
    "requests": "2.34.2",
    "starlette": "1.10.0",
}
missing_constraints = [
    f"{name}=={version}"
    for name, version in required_constraints.items()
    if constraint_pins.get(name) != version
]
check(not missing_constraints, "constraints.txt pins the tested transitive dependencies", f"backend/constraints.txt must pin: {missing_constraints}")
check("-c constraints.txt" in build_cmd, "Build command applies constraints.txt", "render.yaml buildCommand must install with -c constraints.txt")

dev_path = ROOT / "backend" / "requirements-dev.txt"
dev_requirements = read(dev_path) if dev_path.exists() else ""
check(
    "-r requirements.txt" in dev_requirements
    and "-c constraints.txt" in dev_requirements
    and re.search(r"^pytest==", dev_requirements, flags=re.M) is not None,
    "requirements-dev.txt adds pytest with runtime + constraints",
    "backend/requirements-dev.txt must include -r requirements.txt, -c constraints.txt and a pinned pytest",
)
check(re.search(r"^pytest==", requirements, flags=re.M) is None, "Production requirements exclude pytest", "backend/requirements.txt must not install pytest in production")

# 7. Vercel configuration: one dynamic entry point, no placeholder destination ------------
# vercel.ts is the supported programmatic config filename; the logic it re-exports
# lives in vercel.config.mjs, which is NOT itself a Vercel configuration filename.
vercel_ts = ROOT / "frontend" / "vercel.ts"
vercel_json = ROOT / "frontend" / "vercel.json"
vercel_mjs = ROOT / "frontend" / "vercel.mjs"
vercel_logic = ROOT / "frontend" / "vercel.config.mjs"
check(vercel_ts.exists(), "frontend/vercel.ts exists", "frontend/vercel.ts is missing")
check(not vercel_json.exists() and not vercel_mjs.exists(), "Only one Vercel config file exists (vercel.ts)", "frontend/vercel.json and frontend/vercel.mjs must not exist; Vercel allows one configuration file per project (vercel.ts)")
vercel_entry_text = read(vercel_ts) if vercel_ts.exists() else ""
check("./vercel.config.mjs" in vercel_entry_text and "export const config" in vercel_entry_text, "vercel.ts re-exports the config from vercel.config.mjs", "frontend/vercel.ts must import buildConfig from ./vercel.config.mjs and export const config")
vercel_text = read(vercel_logic) if vercel_logic.exists() else ""
check("RENDER_BACKEND_URL" in vercel_text, "vercel.config.mjs reads RENDER_BACKEND_URL", "frontend/vercel.config.mjs must read the RENDER_BACKEND_URL environment variable")
check("REPLACE_WITH" not in vercel_text and "onrender.com" not in vercel_text, "vercel.config.mjs has no hardcoded or placeholder backend host", "frontend/vercel.config.mjs must not contain a placeholder or hardcoded Render host")
check('"/api/(.*)"' in vercel_text, "vercel.config.mjs forwards /api/* to the backend", "frontend/vercel.config.mjs must rewrite /api/(.*) to RENDER_BACKEND_URL")
check('"/index.html"' in vercel_text, "vercel.config.mjs keeps the SPA fallback", "frontend/vercel.config.mjs must keep the /(.*) -> /index.html SPA fallback")

deployment = read(ROOT / "DEPLOYMENT.md") if (ROOT / "DEPLOYMENT.md").exists() else ""
check("RENDER_BACKEND_URL" in deployment and "vercel.ts" in deployment, "DEPLOYMENT.md documents the new Vercel routing", "DEPLOYMENT.md must document RENDER_BACKEND_URL and frontend/vercel.ts")
check("frontend/vercel.json" not in deployment, "DEPLOYMENT.md has no stale vercel.json instructions", "DEPLOYMENT.md still tells the reader to edit frontend/vercel.json")

# 8. .gitignore ---------------------------------------------------------------------------
gitignore = read(ROOT / ".gitignore") if (ROOT / ".gitignore").exists() else ""
lines = {line.strip() for line in gitignore.splitlines()}
check({".env", "node_modules/", "dist/"} <= lines and "*" not in lines, ".gitignore covers .env, node_modules, dist (and is not a bare '*')", ".gitignore must list .env, node_modules/ and dist/ and must not contain a lone '*'")

print("DocuMind preflight check\n")
for text in passed:
    print(f"  PASS  {text}")
for text in problems:
    print(f"  FAIL  {text}")
print(f"\n{len(passed)} passed, {len(problems)} failed")
sys.exit(1 if problems else 0)
