"""Compatibility endpoints for Supabase document/cache database webhooks."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import hmac
import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from redis.asyncio import Redis
from qdrant_client.http import models

from app.core.config import settings
from app.documents.repository import DocumentRepositoryError, SupabaseDocumentRepository
from app.documents.queue import enqueue_document_job
from app.services.qdrant_service import ensure_rag_document_id_index, get_qdrant_client

logger = logging.getLogger(__name__)
router = APIRouter()
SEMANTIC_CACHE_QUEUE = settings.semantic_cache_queue_name


def _check_webhook_secret(request: Request) -> None:
    expected = os.getenv("SUPABASE_WEBHOOK_SECRET")
    provided = request.headers.get("x-webhook-secret")
    if expected:
        if not provided or not hmac.compare_digest(provided, expected):
            logger.warning("Rejected webhook with invalid x-webhook-secret")
            raise HTTPException(401, "Unauthorized")
        return
    environment = settings.app_env.strip().lower()
    if environment in {"prod", "production"}:
        logger.error("SUPABASE_WEBHOOK_SECRET missing in production; webhook denied")
        raise HTTPException(401, "Unauthorized")
    logger.warning("SUPABASE_WEBHOOK_SECRET is unset; accepting webhook in non-production")


def _webhook_record(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise HTTPException(400, "Invalid webhook payload")
    record = (payload.get("record") or payload.get("new_record") or payload.get("new")
              or payload.get("row"))
    if record is None and isinstance(payload.get("data"), dict):
        data = payload["data"]
        record = (data.get("record") or data.get("new_record") or data.get("new")
                  or data.get("row"))
    if record is None:
        record = payload
    if not isinstance(record, dict):
        raise HTTPException(400, "Webhook record is missing")
    return record


async def _enqueue(queue: str, job: dict[str, Any]) -> None:
    if not settings.redis_url:
        raise HTTPException(503, "Redis queue is not configured")
    redis = Redis.from_url(settings.redis_url, decode_responses=True, socket_connect_timeout=5)
    try:
        await redis.rpush(queue, json.dumps(job, separators=(",", ":")))
    except Exception as error:
        logger.exception("Webhook queue insert failed queue=%s", queue)
        raise HTTPException(503, "Unable to queue webhook job") from error
    finally:
        await redis.aclose()


@router.post("/new-document", status_code=202)
async def new_document(request: Request):
    """Receive inserts from Supabase and queue them for the unified ingestion worker."""
    _check_webhook_secret(request)
    try:
        record = _webhook_record(await request.json())
        document_id = record.get("id") or record.get("file_id") or record.get("uuid")
        storage_path = record.get("storage_path")
        filename = record.get("file_name")
        missing = [key for key, value in (("id", document_id), ("storage_path", storage_path),
                                           ("file_name", filename)) if not value]
        if missing:
            raise HTTPException(400, f"Missing required fields: {', '.join(missing)}")
        await enqueue_document_job({
            "uuid": str(document_id), "storage_path": str(storage_path),
            "file_name": str(filename), "record": record, "attempt": 0,
        })
        logger.info("Document webhook queued id=%s", document_id)
        return {"status": "queued", "id": str(document_id)}
    except HTTPException:
        raise
    except Exception as error:
        logger.exception("Document webhook failed")
        raise HTTPException(500, "Document webhook processing failed") from error


@router.post("/delete-document")
async def delete_document(request: Request):
    """Compatibility delete hook removes indexed chunks; metadata/storage deletion is handled by the document API."""
    _check_webhook_secret(request)
    try:
        record = _webhook_record(await request.json())
        document_id = record.get("id") or record.get("file_id") or record.get("uuid")
        if not document_id:
            raise HTTPException(400, "Missing document id")
        collection = settings.qdrant_rag_collection_name
        if not collection:
            raise HTTPException(503, "RAG collection is not configured")
        qdrant = get_qdrant_client()
        await ensure_rag_document_id_index(qdrant)
        await qdrant.delete(
            collection_name=collection,
            points_selector=models.FilterSelector(filter=models.Filter(must=[
                models.FieldCondition(key="metadata.document_id",
                                      match=models.MatchValue(value=str(document_id))),
            ])),
            wait=True,
        )
        return {"status": "deleted", "id": str(document_id)}
    except HTTPException:
        raise
    except Exception as error:
        logger.exception("Document vector deletion failed")
        raise HTTPException(502, "Failed to delete document vectors") from error


@router.post("/cache-query", status_code=202)
async def cache_query(request: Request):
    """Queue inserted cached_quries rows for vectorization in the same backend process."""
    _check_webhook_secret(request)
    payload = await request.json()
    if not isinstance(payload, dict):
        raise HTTPException(400, "Invalid webhook payload")
    event = payload.get("type") or payload.get("eventType") or payload.get("event_type") or payload.get("event")
    table = payload.get("table") or payload.get("table_name") or payload.get("tablename")
    schema = payload.get("schema") or payload.get("schema_name") or "public"
    record = _webhook_record(payload)
    if table != "cached_quries":
        return {"status": "skipped", "reason": "wrong_table"}
    if str(event).upper() != "INSERT":
        return {"status": "skipped", "reason": "unsupported_event"}
    row_id = record.get("id")
    if not row_id:
        raise HTTPException(400, "Missing cached query id")
    await _enqueue(SEMANTIC_CACHE_QUEUE, {
        "cached_query_id": str(row_id), "event": "INSERT", "table": "cached_quries",
        "schema": schema, "attempt": 0,
    })
    logger.info("Semantic cache webhook queued id=%s", row_id)
    return {"status": "queued", "id": str(row_id)}


async def run_semantic_cache_worker(stop: Any) -> None:
    """Worker for the legacy cached_quries table, without a second process or Supabase SDK."""
    if not settings.redis_url:
        logger.error("Semantic cache worker stopped: REDIS_URL is not configured")
        return
    redis = Redis.from_url(settings.redis_url, decode_responses=True, socket_connect_timeout=5)
    repository = SupabaseDocumentRepository()
    max_retries = max(1, int(os.getenv("SEMANTIC_CACHE_JOB_MAX_RETRIES", "5")))
    logger.info("Semantic cache vectorization worker started queue=%s", SEMANTIC_CACHE_QUEUE)
    try:
        while not stop.is_set():
            try:
                item = await redis.blpop(SEMANTIC_CACHE_QUEUE, timeout=2)
            except Exception:
                logger.exception("Semantic cache queue read failed; retrying")
                await asyncio.sleep(2)
                continue
            if not item:
                continue
            _, raw_job = item
            try:
                job = json.loads(raw_job)
                cached_query_id = str(job.get("cached_query_id") or job.get("id") or "")
                if not cached_query_id:
                    logger.warning("Skipping semantic-cache job without row id")
                    continue
                rows, _ = await repository.request("GET", "cached_quries", params={
                    "select": "id,query,answer,created_by,session_id,model_name,source_type,metadata,is_vectorized",
                    "id": f"eq.{cached_query_id}", "limit": "1",
                })
                if not rows:
                    logger.warning("Cached query row no longer exists id=%s", cached_query_id)
                    continue
                row = rows[0]
                if row.get("is_vectorized"):
                    continue
                # Semantic cache lookup is scoped to an authenticated user. A
                # nullable created_by must never turn a staff cache row into an
                # unowned (potentially globally visible) vector.
                created_by = row.get("created_by")
                if not created_by:
                    logger.warning("Skipping cached query without owner id=%s", cached_query_id)
                    continue
                query, answer = row.get("query"), row.get("answer")
                if not isinstance(query, str) or not query.strip() or not isinstance(answer, str) or len(answer.strip()) < 30:
                    logger.info("Skipping non-cacheable stored answer id=%s", cached_query_id)
                    continue
                from app.agents.cache_admission import run_cache_admission_agent
                from app.agents.prompts import get_agent_prompt_revision
                admission = await run_cache_admission_agent(query, answer)
                if not admission["admitted"]:
                    logger.info("Stored cached query denied by admission agent id=%s reason=%s",
                                cached_query_id, admission["reason"])
                    continue
                from app.api.dependencies import get_semantic_cache
                normalized = get_semantic_cache()._normalize_query(query)
                await get_semantic_cache().store(
                    normalized, answer, user_id=str(created_by),
                    session_id=str(row.get("session_id") or "") or None,
                    extra_payload={"cached_query_id": cached_query_id,
                                   "source": "supabase.cached_quries",
                                   "model_name": row.get("model_name"),
                                   "source_type": row.get("source_type"),
                                   "route": "generic", "route_version": "2",
                                   "prompt_revision": await get_agent_prompt_revision()},
                )
                from datetime import datetime, timezone
                await repository.request("PATCH", "cached_quries", params={
                    "id": f"eq.{cached_query_id}",
                }, payload={"normalized_query": normalized, "is_vectorized": True,
                            "vectorized_at": datetime.now(timezone.utc).isoformat()}, prefer="return=minimal")
                logger.info("Cached query vectorized id=%s", cached_query_id)
            except asyncio.CancelledError:
                await redis.lpush(SEMANTIC_CACHE_QUEUE, raw_job)
                raise
            except Exception:
                try:
                    failed_job = json.loads(raw_job)
                except (ValueError, TypeError):
                    failed_job = {}
                attempt = int(failed_job.get("attempt") or 0)
                logger.exception("Semantic cache vectorization failed attempt=%s", attempt + 1)
                if attempt + 1 < max_retries:
                    failed_job["attempt"] = attempt + 1
                    await asyncio.sleep(min(10, 2 ** attempt))
                    await redis.rpush(SEMANTIC_CACHE_QUEUE,
                                      json.dumps(failed_job, separators=(",", ":")))
    finally:
        await redis.aclose()
        logger.info("Semantic cache vectorization worker stopped")
