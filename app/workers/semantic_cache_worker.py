import asyncio
import logging
import os

from app.services.redis_queue import (
    SEMANTIC_CACHE_QUEUE_NAME,
    add_to_queue_named,
    pop_from_queue_named,
)
from app.services.semantic_cache import SemanticCacheService
from app.services.supabase_client import SupabaseClient


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger(__name__)


async def semantic_cache_worker():
    logger.info("Semantic Cache Worker started queue=%s", SEMANTIC_CACHE_QUEUE_NAME)

    supabase = SupabaseClient()
    semantic_cache = SemanticCacheService()

    max_retries = int(os.getenv("SEMANTIC_CACHE_JOB_MAX_RETRIES", "5"))

    while True:
        job = None
        try:
            job = await pop_from_queue_named(SEMANTIC_CACHE_QUEUE_NAME)
        except Exception:
            logger.exception("Redis pop failed; sleeping")
            await asyncio.sleep(2)
            continue

        if not job:
            await asyncio.sleep(0.2)
            continue

        cached_query_id = job.get("cached_query_id") or job.get("id")
        attempt = int(job.get("attempt", 0))

        if not cached_query_id:
            logger.warning("Skipping job missing cached_query_id job=%s", job)
            continue

        try:
            row = supabase.fetch_cached_query_by_id(str(cached_query_id))
            if not isinstance(row, dict):
                logger.warning("cached_quries row not found id=%s", cached_query_id)
                continue

            result = semantic_cache.vectorize_row_if_needed(row)
            if result.get("status") != "vectorized":
                logger.info(
                    "Vectorization skipped id=%s reason=%s",
                    cached_query_id,
                    result.get("reason"),
                )
                continue

            normalized = result.get("normalized_query") or ""
            supabase.mark_cached_query_vectorized(str(cached_query_id), normalized)
            logger.info("Vectorized and marked Supabase row id=%s", cached_query_id)

        except Exception as e:
            logger.exception("Vectorization job failed id=%s attempt=%s", cached_query_id, attempt)
            if attempt + 1 < max_retries:
                # Best-effort retry; requeue with incremented attempt.
                retry_job = dict(job)
                retry_job["attempt"] = attempt + 1
                await add_to_queue_named(SEMANTIC_CACHE_QUEUE_NAME, retry_job)
                await asyncio.sleep(min(10, 2 ** attempt))
            else:
                logger.error("Dropping job after max retries id=%s err=%s", cached_query_id, e)


if __name__ == "__main__":
    asyncio.run(semantic_cache_worker())

