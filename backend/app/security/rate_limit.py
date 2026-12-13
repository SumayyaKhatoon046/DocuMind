"""A tiny in-memory rate limiter (sliding window), one counter per key.

It lives in memory, so it resets when the server restarts and it only counts requests that
reach THIS process. That is correct for the single-process setup this project uses (see
DEPLOYMENT.md, "Why one worker"); a bigger deployment would use Redis instead.

Phase 4: the error message can be customised (the default text is unchanged), and old keys
are swept away now and then. Without the sweep, every new session ID would leave a small
entry behind for as long as the server runs.
"""
import math
import threading
import time
from collections import defaultdict, deque

from app.errors import AppError

_SWEEP_EVERY = 500  # run the cleanup once per this many checks


class RateLimiter:
    def __init__(self, limit: int, window_seconds: float = 60.0, message: str | None = None):
        self.limit = limit
        self.window = window_seconds
        self.message = message or (
            f"Too many uploads. Please wait a minute and try again (limit: {limit} per minute)."
        )
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()
        self._checks = 0

    def _sweep(self, now: float) -> None:
        """Forget keys that have not been used for a whole window. Caller holds the lock."""
        stale = [key for key, hits in self._hits.items() if not hits or now - hits[-1] > self.window]
        for key in stale:
            del self._hits[key]

    def check(self, key: str) -> None:
        """Record one hit for `key` or raise 429 if it made too many in the window."""
        now = time.monotonic()
        with self._lock:
            self._checks += 1
            if self._checks % _SWEEP_EVERY == 0:
                self._sweep(now)
            hits = self._hits[key]
            while hits and now - hits[0] > self.window:
                hits.popleft()
            if len(hits) >= self.limit:
                oldest = hits[0] if hits else now
                retry_after = max(1, math.ceil(oldest + self.window - now))
                raise AppError(
                    429, "RATE_LIMITED", self.message, headers={"Retry-After": str(retry_after)}
                )
            hits.append(now)
