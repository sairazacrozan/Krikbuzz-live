from abc import ABC, abstractmethod
from collections import deque
from dataclasses import dataclass
import logging
import math
import threading
import time
from typing import Any, Callable
import uuid

from redis.exceptions import RedisError

logger = logging.getLogger(__name__)


class RateLimiterUnavailableError(RuntimeError):
    """Raised when distributed rate limiting backend is unavailable."""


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


_SLIDING_WINDOW_LUA = """
local t = redis.call('TIME')
local now_ms = (tonumber(t[1]) * 1000) + math.floor(tonumber(t[2]) / 1000)
local window_ms = tonumber(ARGV[1])
local max_attempts = tonumber(ARGV[2])
local member = tostring(now_ms) .. ':' .. ARGV[3]
local cutoff = now_ms - window_ms

redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', cutoff)
local current = redis.call('ZCARD', KEYS[1])

if current >= max_attempts then
    local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
    local retry_ms = window_ms
    if oldest[2] ~= nil then
        retry_ms = math.max(1, (tonumber(oldest[2]) + window_ms) - now_ms)
    end
    redis.call('PEXPIRE', KEYS[1], math.max(1000, window_ms))
    return {0, 0, math.ceil(retry_ms / 1000)}
end

redis.call('ZADD', KEYS[1], now_ms, member)
redis.call('PEXPIRE', KEYS[1], math.max(1000, window_ms + 1000))
local remaining = math.max(0, max_attempts - (current + 1))
return {1, remaining, 0}
"""


class RedisSlidingWindowRateLimiter(RateLimiter):
    """Atomic Redis sorted-set rolling-window rate limiter shared across instances."""

    def __init__(
        self,
        redis_client: Any,
        *,
        max_attempts: int = 5,
        window_seconds: float = 10.0,
        scope: str = "chat",
        key_prefix: str = "krikbuzz",
    ) -> None:
        self.redis_client = redis_client
        self.max_attempts = max(1, int(max_attempts))
        self.window_seconds = max(0.5, float(window_seconds))
        self.scope = (scope or "default").strip()
        self.key_prefix = (key_prefix or "krikbuzz").strip().rstrip(":")
        self._script = redis_client.register_script(_SLIDING_WINDOW_LUA)

    def _key(self, user_id: int) -> str:
        return f"{self.key_prefix}:ratelimit:{self.scope}:{user_id}"

    def check_and_record(self, user_id: int) -> RateLimitDecision:
        window_ms = max(500, int(round(self.window_seconds * 1000)))
        nonce = uuid.uuid4().hex[:12]
        key = self._key(user_id)
        try:
            raw = self._script(
                keys=[key],
                args=[window_ms, self.max_attempts, nonce],
            )
            allowed = bool(int(raw[0]) == 1)
            remaining = max(0, int(raw[1]))
            retry_after = max(0, int(raw[2]))
            return RateLimitDecision(
                allowed=allowed,
                limit=self.max_attempts,
                remaining=remaining,
                retry_after_seconds=retry_after,
                window_seconds=self.window_seconds,
            )
        except (RedisError, OSError, TimeoutError, TypeError, ValueError, IndexError) as exc:
            logger.warning(
                "Distributed rate limiter error scope=%s (%s)",
                self.scope,
                type(exc).__name__,
            )
            raise RateLimiterUnavailableError(
                "Rate limiting service temporarily unavailable. Please try again."
            ) from exc

    def reset(self) -> None:
        pattern = f"{self.key_prefix}:ratelimit:{self.scope}:*"
        try:
            keys = list(self.redis_client.scan_iter(match=pattern))
            if keys:
                self.redis_client.delete(*keys)
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning(
                "Failed resetting distributed rate limiter scope=%s (%s)",
                self.scope,
                type(exc).__name__,
            )
