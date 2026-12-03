"""REAL Gemini verification script. NOT RUN without GEMINI_API_KEY.

Usage (PowerShell):
  $env:GEMINI_API_KEY="..."
  .\.venv\Scripts\python.exe scripts\verify_gemini.py --pdf path\to\file.pdf --docx path\to\file.docx

It makes real Gemini calls and prints only pass/fail status, never the key.
"""
import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.rag import embeddings, generation  # noqa: E402


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pdf", required=True)
    parser.add_argument("--docx", required=True)
    args = parser.parse_args()
    settings = get_settings()
    if not embeddings.is_configured():
        print("NOT RUN: GEMINI_API_KEY is not configured.")
        return 2

    dim = settings.embedding_dimensions
    vec = embeddings.embed_query("test query")
    print(f"REAL-PASS: embed_query returned {len(vec)} dimensions" if len(vec) == dim else "REAL-FAIL: query dimension mismatch")

    answer = generation.generate_answer("What is this?", [{"filename": "a", "page": 1, "text": "DocuMind is a document Q&A app."}])
    print("REAL-PASS: generate_answer returned text" if answer else "REAL-FAIL: empty answer")

    with TestClient(create_app()) as client:
        session = client.post("/auth/csrf").headers  # warm app; development session can be anonymous
        sid = "11111111-1111-4111-8111-111111111111"
        headers = {"X-Session-ID": sid}
        for path, mime in ((args.pdf, "application/pdf"), (args.docx, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")):
            with open(path, "rb") as fh:
                up = client.post("/documents/upload", headers=headers, files={"files": (Path(path).name, fh, mime)})
            print(f"{'REAL-PASS' if up.status_code == 201 else 'REAL-FAIL'}: upload {Path(path).name} status={up.status_code}")
        for _ in range(60):
            docs = client.get("/documents", headers=headers).json().get("documents", [])
            if docs and all(d["status"] in ("ready", "failed") for d in docs):
                break
            await asyncio.sleep(2)
        print("REAL-PASS: documents reached terminal state" if docs else "REAL-FAIL: no documents")
        chat = client.post("/chat", headers=headers, json={"question": "What is this document about?"})
        print(f"{'REAL-PASS' if chat.status_code == 200 else 'REAL-FAIL'}: chat status={chat.status_code}")
        fallback = client.post("/chat", headers=headers, json={"question": "What is the capital of Mars in 1800 BCE?"})
        body = fallback.json()
        ok = fallback.status_code == 200 and body.get("answer") == generation.FALLBACK_ANSWER
        print(f"{'REAL-PASS' if ok else 'REAL-FAIL'}: fallback answer")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
