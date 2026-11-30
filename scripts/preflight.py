"""Pre-release safety check for DocuMind (Phase 5). Uses ONLY the Python standard library.

Run it from the project folder (the one that contains backend/ and frontend/):
    python scripts\\preflight.py            (Windows CMD)

It reads files only; it changes nothing and needs no internet or packages. It checks the
things that most often go wrong when deploying:
  * no secrets or .env files in the project (a leaked key in a ZIP or Git repo is an incident)
  * no junk folders (node_modules, venv, __pycache__, dist, .git) that must not be shipped
  * no hardcoded localhost in the frontend (except the development-only fallback)
  * CORS reads ALLOWED_ORIGINS and never uses "*"
  * render.yaml: 0.0.0.0, $PORT, health check, full Python version, secrets not stored in the file
  * .python-version exists, is a full version, and matches render.yaml
Exit code 0 = all checks passed, 1 = at least one problem.
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {"node_modules", ".git", ".venv", "venv", "__pycache__", "dist", ".pytest_cache", ".ruff_cache"}
TEXT_SUFFIXES = {".py", ".js", ".jsx", ".mjs", ".json", ".md", ".yaml", ".yml", ".txt", ".html", ".css", ".example", ".toml", ""}

problems: list[str] = []
passed: list[str] = []


def check(ok: bool, ok_text: str, bad_text: str) -> None:
    (passed if ok else problems).append(ok_text if ok else bad_text)


def all_files():
    for path in ROOT.rglob("*"):
        if path.is_file() and not (set(path.relative_to(ROOT).parts[:-1]) & SKIP_DIRS):
            yield path


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


# 1. Junk folders and .env files that must not be shipped ---------------------------------
junk = sorted(
    {p.relative_to(ROOT).as_posix() for p in ROOT.rglob("*") if p.name in SKIP_DIRS - {".pytest_cache", ".ruff_cache"} and p.is_dir()}
)
check(not junk, "No node_modules / venv / __pycache__ / dist / .git folders", f"Remove these folders before shipping: {junk}")
env_files = sorted(rel(p) for p in all_files() if p.name == ".env" or (p.name.startswith(".env.") and p.name != ".env.example") or p.suffix == ".env")
check(not env_files, "No .env files", f"Real .env files found (never ship them): {env_files}")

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
    text = read(path)
    for pattern, label in KEY_SHAPES:
        if pattern.search(text):
            leaks.append(f"{rel(path)}: looks like a {label}")
    for match in ASSIGNED.finditer(text):
        value = match.group(2)
        # Placeholders and empty values are fine. Anything else (when in a non-test file) is not.
        harmless = value.startswith(("REPLACE_", "<", "$", "your", "...")) or value in {"", "''", '""'}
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
check(names and all(n.startswith("VITE_") for n in names), "frontend/.env.example has only VITE_ variables", f"Unexpected variables in frontend/.env.example: {names}")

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
check(re.search(r"healthCheckPath:\s*/health\b", render) is not None, "Render health check path is /health", "render.yaml needs healthCheckPath: /health")
yaml_version = re.search(r'key:\s*PYTHON_VERSION\s*\n\s*value:\s*"?(\d+\.\d+\.\d+)"?', render)
check(yaml_version is not None, "render.yaml sets a full PYTHON_VERSION", "render.yaml needs PYTHON_VERSION as a FULL version like 3.11.11")
secret_blocks = re.findall(r"key:\s*(GOOGLE_API_KEY|INDEX_SIGNING_KEY|ALLOWED_ORIGINS)\s*\n\s*(\S+)", render)
check(all(v.startswith("sync:") for _, v in secret_blocks) and len(secret_blocks) == 3, "render.yaml keeps secrets and origins out of the file (sync: false)", "render.yaml must declare GOOGLE_API_KEY, INDEX_SIGNING_KEY and ALLOWED_ORIGINS with 'sync: false' (no values)")
pv_file = ROOT / ".python-version"
pv = read(pv_file).strip() if pv_file.exists() else ""
check(re.fullmatch(r"\d+\.\d+\.\d+", pv) is not None, f".python-version is a full version ({pv})", ".python-version is missing or not a full version like 3.11.11")
check(yaml_version is not None and pv == yaml_version.group(1), ".python-version matches render.yaml", "Python version in .python-version and render.yaml differ")
check(pv.startswith("3.11."), "Python is 3.11.x", f"Project targets Python 3.11 but the version is {pv!r}")

# 6. .gitignore ---------------------------------------------------------------------------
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
