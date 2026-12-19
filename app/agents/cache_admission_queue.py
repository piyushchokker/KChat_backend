"""Redis queue for asynchronous semantic-cache admission jobs."""

from __future__ import annotations

import json
from typing import Any

from redis.asyncio import Redis

from app.core.config import settings


async def enqueue_cache_admission_job(job: dict[str, Any]) -> None:
    if not settings.redis_url:
        raise RuntimeError("REDIS_URL is not configured")
    redis = Redis.from_url(settings.redis_url, decode_responses=True, socket_connect_timeout=5)
    try:
        await redis.rpush(settings.cache_admission_queue_name,
                          json.dumps(job, separators=(",", ":")))
    finally:
        await redis.aclose()
