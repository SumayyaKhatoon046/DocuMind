"""Progressive per-account login backoff (Batch 1 Task 12).

The fixed-window auth rate limiter bounds attempts per minute; this tracker adds the
escalating part: after ``threshold`` consecutive failed logins for one normalized email,
further attempts are refused (429) until a cooldown elapses. The cooldown doubles with
every additional failure -- ``base * 2 ** (failures - threshold)`` -- capped at
``max_seconds``. A successful login resets the counter immediately.

State is keyed by a hash of the normalized email (the address itself is never stored or
logged) and lives in memory per process, matching the single-worker deployment
assumption of the rate limiters. Entries idle longer than ``reset_seconds`` are forgotten.
"""
import hashlib
import math
import threading
import time
from typing import Callable

from app.errors import AppError

# Attempts idle for this long no longer count as "consecutive" failures.
RESET_SECONDS = 900.0


class LoginBackoff:
    def __init__(
        self,
        threshold: int = 3,
        base_seconds: float = 1.0,
        max_seconds: float = 30.0,
        *,
        reset_seconds: float = RESET_SECONDS,
        now: Callable[[], float] = time.monotonic,
    ) -> None:
        if threshold < 1:
            raise ValueError("threshold must be at least 1")
        if base_seconds <= 0 or max_seconds <= 0 or max_seconds < base_seconds:
            raise ValueError("backoff durations must be positive and max >= base")
        self.threshold = threshold
        self.base_seconds = float(base_seconds)
        self.max_seconds = float(max_seconds)
        self.reset_seconds = float(reset_seconds)
        self._now = now
        self._lock = threading.Lock()
        # key -> (consecutive_failures, last_failure_monotonic)
        self._state: dict[str, tuple[int, float]] = {}

    @staticmethod
    def _key(email: str) -> str:
        return hashlib.sha256(email.encode("utf-8")).hexdigest()[:32]

    def cooldown_seconds(self, failures: int) -> float:
        """Cooldown that must elapse after `failures` consecutive failures (0 below threshold)."""
        if failures < self.threshold:
            return 0.0
        return min(self.max_seconds, self.base_seconds * (2 ** (failures - self.threshold)))

    def _current_locked(self, key: str, now: float) -> tuple[int, float] | None:
        entry = self._state.get(key)
        if entry is None:
            return None
        if now - entry[1] > self.reset_seconds:
            del self._state[key]
            return None
        return entry

    def check(self, email: str) -> None:
        """Raise 429 while this account is inside its escalating cooldown."""
        key = self._key(email)
        now = self._now()
        with self._lock:
            entry = self._current_locked(key, now)
            if entry is None:
                return
            failures, last = entry
            remaining = self.cooldown_seconds(failures) - (now - last)
            if remaining <= 0:
                return
        wait = max(1, math.ceil(remaining))
        raise AppError(
            429,
            "RATE_LIMITED",
            f"Too many failed sign-in attempts for this account. "
            f"Please wait {wait} second(s) and try again.",
        )

    def record_failure(self, email: str) -> None:
        key = self._key(email)
        now = self._now()
        with self._lock:
            entry = self._current_locked(key, now)
            failures = (entry[0] if entry else 0) + 1
            self._state[key] = (failures, now)

    def record_success(self, email: str) -> None:
        with self._lock:
            self._state.pop(self._key(email), None)
