"""Redis queue publishing with idempotency for duplicate database webhooks."""

from __future__ import annotations

import json
from typing import Any

from redis.asyncio import Redis

from app.core.config import settings


def document_reservation_key(document_id: str) -> str:
    return f"document_ingest:queued:{document_id}"


async def release_document_reservation(redis: Redis, document_id: str) -> None:
    """Release a webhook dedupe key after a job reaches a terminal state."""
    if document_id and document_id != "unknown":
        await redis.delete(document_reservation_key(document_id))


async def enqueue_document_job(job: dict[str, Any]) -> bool:
    document_id = str(job.get("uuid") or job.get("id") or "").strip()
    if not document_id:
        raise ValueError("Document job id is required")
    if not settings.redis_url:
        raise RuntimeError("REDIS_URL is not configured")
    redis = Redis.from_url(settings.redis_url, decode_responses=True, socket_connect_timeout=5)
    key = document_reservation_key(document_id)
    try:
        reserved = await redis.set(key, "1", nx=True, ex=7 * 24 * 60 * 60)
        if not reserved:
            return False
        await redis.rpush(settings.document_queue_name, json.dumps(job, separators=(",", ":")))
        return True
    except Exception:
        await redis.delete(key)
        raise
    finally:
        await redis.aclose()
