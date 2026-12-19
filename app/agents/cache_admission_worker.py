"""Background worker that judges and stores eligible semantic-cache entries."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any

from redis.asyncio import Redis

from app.core.config import settings

logger = logging.getLogger(__name__)


async def run_cache_admission_worker(stop: asyncio.Event) -> None:
    if not settings.redis_url:
        logger.error("Cache admission worker stopped: REDIS_URL is not configured")
        return

    redis = Redis.from_url(settings.redis_url, decode_responses=True, socket_connect_timeout=5)
    max_retries = max(1, int(os.getenv("CACHE_ADMISSION_JOB_MAX_RETRIES", "4")))
    logger.info("Cache admission worker started queue=%s", settings.cache_admission_queue_name)
    try:
        while not stop.is_set():
            try:
                item = await redis.blpop(settings.cache_admission_queue_name, timeout=2)
            except Exception:
                logger.exception("Cache admission queue read failed; retrying")
                await asyncio.sleep(2)
                continue
            if not item:
                continue

            _, raw_job = item
            job: dict[str, Any] = {}
            session_id = "unknown"
            try:
                job = json.loads(raw_job)
                session_id = str(job.get("session_id") or "unknown")
                query, answer, user_id = job.get("query"), job.get("answer"), job.get("user_id")
                if not all(isinstance(value, str) and value.strip()
                           for value in (query, answer, user_id)):
                    raise ValueError("Cache admission job is missing query, answer, or user id")

                from app.observability import RecorderFactory
                trace = job.get("trace") if isinstance(job.get("trace"), dict) else {}
                observability = RecorderFactory.create(
                    auth_user_id=trace.get("auth_user_id"), trace_id=trace.get("trace_id"),
                    query_id=trace.get("query_id"), app_user_id=trace.get("app_user_id"),
                    conversation_id=trace.get("conversation_id"), session_id=session_id,
                    parent_event_id=trace.get("parent_event_id"),
                )
                logger.info("🔄 session_id=%s stage=cache_admission_job status=started", session_id)
                from app.agents.cache_admission import run_cache_admission_agent
                admission = await run_cache_admission_agent(
                    query, answer, session_id=session_id,
                    retrieval_requested=bool(job.get("retrieval_requested")),
                    retrieval_error=job.get("retrieval_error"),
                    retrieved_chunk_count=int(job.get("retrieved_chunk_count") or 0),
                    observability=observability,
                )

                observability.record("agent.cache_admission", admitted=admission["admitted"],
                                     reason=admission["reason"], cost_usd=0,
                                     cost_status="measured")
                if not admission["admitted"]:
                    observability.record("cache.semantic_store", status="skipped",
                                         reason=admission["reason"], cost_usd=0,
                                         cost_status="measured")
                    logger.info("⏭️ session_id=%s stage=semantic_cache_store status=skipped reason=agent_rejected",
                                session_id)
                    await observability.flush()
                    continue

                from app.api.dependencies import get_semantic_cache
                from app.agents.prompts import get_agent_prompt_revision
                store_started = asyncio.get_running_loop().time()
                point_id = await get_semantic_cache().store(
                    query, answer, user_id=user_id, session_id=session_id,
                    sources=job.get("sources") if isinstance(job.get("sources"), list) else [],
                    extra_payload={
                        "route": "rag_generic" if job.get("retrieval_requested") else "generic",
                        "route_version": "2",
                        "prompt_revision": job.get("prompt_revision") or await get_agent_prompt_revision(),
                    },
                )
                observability.record("cache.semantic_store", started=store_started,
                                     status="ok" if point_id else "skipped")
                logger.info("✅ session_id=%s stage=cache_admission_job status=complete decision=admit stored=%s",
                            session_id, bool(point_id))
                await observability.flush()
            except asyncio.CancelledError:
                await redis.lpush(settings.cache_admission_queue_name, raw_job)
                raise
            except Exception as error:
                attempt = int(job.get("attempt") or 0)
                logger.exception("❌ session_id=%s stage=cache_admission_job status=failed attempt=%s error=%s",
                                 session_id, attempt + 1, type(error).__name__)
                if attempt + 1 < max_retries:
                    job["attempt"] = attempt + 1
                    await asyncio.sleep(min(10, 2 ** attempt))
                    await redis.rpush(settings.cache_admission_queue_name,
                                      json.dumps(job, separators=(",", ":")))
    finally:
        await redis.aclose()
        logger.info("Cache admission worker stopped")
