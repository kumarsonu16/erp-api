from functools import lru_cache
from typing import Protocol

import redis

from app.config import get_settings


class RateLimiter(Protocol):
    def hit(self, key: str) -> int: ...
    def count(self, key: str) -> int: ...
    def reset(self, key: str) -> None: ...


class InMemoryRateLimiter:
    """Fixed window counter; for tests and single-process use only."""

    def __init__(self, window_seconds: int = 900) -> None:
        self.window = window_seconds
        self._data: dict[str, tuple[int, float]] = {}

    def _now(self) -> float:
        import time

        return time.monotonic()

    def hit(self, key: str) -> int:
        n, start = self._data.get(key, (0, self._now()))
        if self._now() - start >= self.window:
            n, start = 0, self._now()
        self._data[key] = (n + 1, start)
        return n + 1

    def count(self, key: str) -> int:
        n, start = self._data.get(key, (0, 0.0))
        return n if self._now() - start < self.window else 0

    def reset(self, key: str) -> None:
        self._data.pop(key, None)


class RedisRateLimiter:
    def __init__(self, client: redis.Redis, window_seconds: int = 900) -> None:
        self.r = client
        self.window = window_seconds

    def hit(self, key: str) -> int:
        k = f"ratelimit:{key}"
        n = int(self.r.incr(k))  # type: ignore[arg-type]
        if n == 1:
            self.r.expire(k, self.window)
        return n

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
