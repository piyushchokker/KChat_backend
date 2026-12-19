"""Shared, identity-scoped rate limiting for expensive backend operations."""

from __future__ import annotations

import asyncio
import hashlib
import time
from functools import lru_cache

from fastapi import HTTPException, status
from redis.asyncio import Redis

from app.core.config import settings

_memory_lock = asyncio.Lock()
_memory_windows: dict[str, tuple[int, float]] = {}


@lru_cache(maxsize=1)
def _redis() -> Redis | None:
    if not settings.redis_url:
        return None
    return Redis.from_url(settings.redis_url, decode_responses=True, socket_connect_timeout=3)


async def enforce_rate_limit(subject: str, *, action: str, limit: int, window_seconds: int) -> None:
    """Raise 429 when the identified account exceeds a fixed-window limit."""
    subject_hash = hashlib.sha256(subject.encode("utf-8")).hexdigest()
    key = f"kchat:ratelimit:{action}:{subject_hash}"
    client = _redis()
    try:
        if client is not None:
            count, ttl = await client.eval(
                "local n=redis.call('INCR',KEYS[1]); "
                "if n==1 then redis.call('EXPIRE',KEYS[1],ARGV[1]); end; "
                "return {n,redis.call('TTL',KEYS[1])}",
                1, key, window_seconds,
            )
            retry_after = max(1, int(ttl))
        elif settings.app_env.strip().lower() in {"prod", "production"}:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                                "Rate limiting is unavailable")
        else:
            now = time.monotonic()
            async with _memory_lock:
                count, expires = _memory_windows.get(key, (0, now + window_seconds))
                if now >= expires:
                    count, expires = 0, now + window_seconds
                count += 1
                _memory_windows[key] = (count, expires)
            retry_after = max(1, int(expires - now))
    except HTTPException:
        raise
    except Exception as error:
        if settings.app_env.strip().lower() in {"prod", "production"}:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                                "Rate limiting is unavailable") from error
        # Development keeps local execution usable if Redis is temporarily down.
        now = time.monotonic()
        async with _memory_lock:
            count, expires = _memory_windows.get(key, (0, now + window_seconds))
            if now >= expires:
                count, expires = 0, now + window_seconds
            count += 1
            _memory_windows[key] = (count, expires)
        retry_after = max(1, int(expires - now))

    if int(count) > limit:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS,
                            "Rate limit exceeded. Please try again later.",
                            headers={"Retry-After": str(retry_after)})


async def close_rate_limiter() -> None:
    client = _redis()
    if client is not None:
        await client.aclose()
        _redis.cache_clear()
