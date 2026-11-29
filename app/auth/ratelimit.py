import threading
import time
from functools import lru_cache
from typing import Protocol

import redis

from app.config import get_settings


class RateLimiter(Protocol):
    def hit(self, key: str) -> int:
        """Atomically record an attempt and return the new count in the window."""
        ...

    def count(self, key: str) -> int: ...
    def reset(self, key: str) -> None: ...


class InMemoryRateLimiter:
    """Thread-safe fixed window counter; for tests and single-process use only."""

    def __init__(self, window_seconds: int = 900) -> None:
        self.window = window_seconds
        self._data: dict[str, tuple[int, float]] = {}
        self._lock = threading.Lock()

    def hit(self, key: str) -> int:
        with self._lock:
            now = time.monotonic()
            n, start = self._data.get(key, (0, now))
            if now - start >= self.window:
                n, start = 0, now
            self._data[key] = (n + 1, start)
            return n + 1

    def count(self, key: str) -> int:
        with self._lock:
            n, start = self._data.get(key, (0, 0.0))
            return n if time.monotonic() - start < self.window else 0

    def reset(self, key: str) -> None:
        with self._lock:
            self._data.pop(key, None)


# INCR and EXPIRE run as one atomic server-side script, so a crash can never
# leave a counter without a TTL.
_HIT_LUA = """
local n = redis.call('INCR', KEYS[1])
if n == 1 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
return n
"""


class RedisRateLimiter:
    def __init__(self, client: redis.Redis, window_seconds: int = 900) -> None:
        self.r = client
        self.window = window_seconds
        self._hit = client.register_script(_HIT_LUA)

    def hit(self, key: str) -> int:
        return int(self._hit(keys=[f"ratelimit:{key}"], args=[self.window]))

    def count(self, key: str) -> int:
        return int(self.r.get(f"ratelimit:{key}") or 0)  # type: ignore[arg-type]

    def reset(self, key: str) -> None:
        self.r.delete(f"ratelimit:{key}")


@lru_cache
def _redis_limiter() -> RedisRateLimiter:
    return RedisRateLimiter(redis.Redis.from_url(get_settings().redis_url))


def get_login_limiter() -> RateLimiter:
    """FastAPI dependency; tests override with an InMemoryRateLimiter."""
    return _redis_limiter()
