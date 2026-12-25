from abc import ABC, abstractmethod
from collections import deque
from dataclasses import dataclass
import math
import threading
import time
from typing import Callable


@dataclass(frozen=True)
class RateLimitDecision:
    """Result of evaluating a per-user sliding-window submission check."""

    allowed: bool
    limit: int
    remaining: int
    retry_after_seconds: int
    window_seconds: float


class RateLimiter(ABC):
    """Abstraction allowing swap between in-memory and Redis sliding-window limiters."""

    @abstractmethod
    def check_and_record(self, user_id: int) -> RateLimitDecision:
        """Evaluate whether user_id may proceed and record attempt when permitted."""

    @abstractmethod
    def reset(self) -> None:
        """Clear tracked windows (used in test isolation)."""


class RollingWindowRateLimiter(RateLimiter):
    """Thread-safe per-user rolling-window rate limiter with bounded memory cleanup."""

    def __init__(
        self,
        max_attempts: int = 5,
        window_seconds: float = 10.0,
        clock: Callable[[], float] = time.monotonic,
        max_tracked_users: int = 50000,
    ) -> None:
        self.max_attempts = max(1, int(max_attempts))
        self.window_seconds = max(0.5, float(window_seconds))
        self.clock = clock
        self.max_tracked_users = max(100, int(max_tracked_users))

        self._lock = threading.Lock()
        self._attempts: dict[int, deque[float]] = {}
        self._ops_since_cleanup = 0

    def _evict_expired(self, dq: deque[float], cutoff: float) -> None:
        while dq and dq[0] <= cutoff:
            dq.popleft()

    def _cleanup_stale_users_locked(self, cutoff: float) -> None:
        stale_keys = []
        for uid, dq in self._attempts.items():
            self._evict_expired(dq, cutoff)
            if not dq:
                stale_keys.append(uid)

        for uid in stale_keys:
            del self._attempts[uid]

        # Hard cap safeguard if cardinality spikes under synthetic load
        if len(self._attempts) > self.max_tracked_users:
            overflow = len(self._attempts) - self.max_tracked_users
            oldest_users = sorted(
                self._attempts.items(),
                key=lambda item: item[1][-1] if item[1] else 0.0,
            )[:overflow]
            for uid, _ in oldest_users:
                self._attempts.pop(uid, None)

    def check_and_record(self, user_id: int) -> RateLimitDecision:
        now = self.clock()
        cutoff = now - self.window_seconds

        with self._lock:
            self._ops_since_cleanup += 1
            if self._ops_since_cleanup >= 256 or len(self._attempts) > self.max_tracked_users:
                self._ops_since_cleanup = 0
                self._cleanup_stale_users_locked(cutoff)

            dq = self._attempts.get(user_id)
            if dq is None:
                dq = deque()
                self._attempts[user_id] = dq
            else:
                self._evict_expired(dq, cutoff)

            if len(dq) >= self.max_attempts:
                retry_after = max(1, math.ceil((dq[0] + self.window_seconds) - now))
                return RateLimitDecision(
                    allowed=False,
                    limit=self.max_attempts,
                    remaining=0,
                    retry_after_seconds=retry_after,
                    window_seconds=self.window_seconds,
                )

            dq.append(now)
            remaining = max(0, self.max_attempts - len(dq))
            return RateLimitDecision(
                allowed=True,
                limit=self.max_attempts,
                remaining=remaining,
                retry_after_seconds=0,
                window_seconds=self.window_seconds,
            )

    def reset(self) -> None:
        with self._lock:
            self._attempts.clear()
            self._ops_since_cleanup = 0
