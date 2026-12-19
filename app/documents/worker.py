"""In-process Redis consumer for document ingestion jobs."""

from __future__ import annotations

import asyncio
import json
import logging
import time

from redis.asyncio import Redis

from app.core.config import settings
from app.documents.extractors import HybridDocumentTextExtractor
from app.documents.ingestion import DocumentIngestionProcessor
from app.documents.queue import release_document_reservation
from app.documents.repository import DocumentRepositoryError, SupabaseDocumentRepository

logger = logging.getLogger(__name__)
QUEUE = settings.document_queue_name


async def run_document_worker(stop: asyncio.Event) -> None:
    """Consume ingestion jobs inside the unified API process; Redis distributes work across replicas."""
    if not settings.redis_url:
        logger.error("\u274c Document worker disabled: REDIS_URL is not configured")
        return
    redis = Redis.from_url(settings.redis_url, decode_responses=True, socket_connect_timeout=5)
    repository = SupabaseDocumentRepository()
    processor = DocumentIngestionProcessor(
        repository,
        extractor=HybridDocumentTextExtractor(),
    )
    logger.info("\u2705 Document ingestion worker started queue=%s", QUEUE)
    try:
        while not stop.is_set():
            try:
                item = await redis.blpop(QUEUE, timeout=2)
            except Exception:
                logger.exception("Document queue read failed; retrying shortly")
                await asyncio.sleep(2)
                continue
            if not item:
                continue
            _, raw_job = item
            try:
                job = json.loads(raw_job)
                if not isinstance(job, dict):
                    raise ValueError("Queue item is not an object")
                document_id = str(job.get("uuid") or job.get("id") or "unknown")
                attempt = int(job.get("attempt") or 0)
                ingestion_started = time.perf_counter()
                logger.info("📄 document_id=%s stage=ingestion status=started attempt=%s",
                            document_id, attempt + 1)
                chunk_count = await processor.process(job)
                logger.info("✅ document_id=%s stage=ingestion status=complete indexed_chunks=%s elapsed_s=%.3f",
                            document_id, chunk_count, time.perf_counter() - ingestion_started)
                try:
                    await release_document_reservation(redis, document_id)
                except Exception:
                    logger.exception("Could not release completed document reservation id=%s", document_id)
            except asyncio.CancelledError:
                await redis.lpush(QUEUE, raw_job)
                raise
            except Exception as error:
                try:
                    job = json.loads(raw_job)
                except (ValueError, TypeError):
                    job = {}
                document_id = str(job.get("uuid") or job.get("id") or "unknown")
                attempt = int(job.get("attempt") or 0)
                logger.exception("❌ document_id=%s stage=ingestion status=failed attempt=%s error=%s",
                                 document_id, attempt + 1, type(error).__name__)
                if attempt + 1 < max(1, settings.document_worker_max_retries):
                    job["attempt"] = attempt + 1
                    await asyncio.sleep(min(30, 2 ** attempt))
                    await redis.rpush(QUEUE, json.dumps(job, separators=(",", ":")))
                else:
                    try:
                        await repository.update_processing_status(document_id, "failed")
                    except DocumentRepositoryError:
                        logger.exception("Could not mark document failed id=%s", document_id)
                    try:
                        await release_document_reservation(redis, document_id)
                    except Exception:
                        logger.exception("Could not release terminal document reservation id=%s", document_id)
    finally:
        await redis.aclose()
        logger.info("Document ingestion worker stopped")
