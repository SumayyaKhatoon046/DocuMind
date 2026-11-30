"""One re-entrant lock per session so two requests never write the same files at once.

The heavy work (reading PDFs, calling Gemini) runs in worker threads, so a normal thread
lock is the right tool. It protects a single server process, which is how Render's free
tier runs this app. Several server processes would need real file locks instead.
"""
import threading

_guard = threading.Lock()
_locks: dict[str, threading.RLock] = {}


def session_lock(session_id: str) -> threading.RLock:
    with _guard:
        return _locks.setdefault(session_id, threading.RLock())
