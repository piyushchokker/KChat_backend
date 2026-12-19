"""Independent startup probes for configured infrastructure and AI providers."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from app.core.config import settings

logger = logging.getLogger("uvicorn")

Check = Callable[[], Awaitable[None]]


class HealthCheckSkipped(Exception):
    """A health check is intentionally disabled because its integration is optional."""


async def _check_supabase() -> None:
    base_url = (settings.supabase_url or settings.next_public_supabase_url or "").rstrip("/")
    key = settings.supabase_key or settings.supabase_anon_key or settings.next_public_supabase_anon_key
    if not base_url or not key:
        raise RuntimeError("SUPABASE_URL and a Supabase API key are required")
    async with httpx.AsyncClient(timeout=8) as client:
        response = await client.get(
            f"{base_url}/rest/v1/users",
            params={"select": "id", "limit": "1"},
            headers={"apikey": key, "Authorization": f"Bearer {key}"},
        )
        response.raise_for_status()


async def _check_app_database() -> None:
    """Probe the configured PostgreSQL app database without relying on Supabase REST."""
    if not settings.app_database_url:
        raise RuntimeError("APP_DATABASE_URL is not configured")
    import psycopg

    async with await psycopg.AsyncConnection.connect(settings.app_database_url, connect_timeout=8) as conn:
        await conn.execute("SELECT 1")


async def _check_qdrant() -> None:
    from app.services.qdrant_service import ensure_rag_collection, get_qdrant_client

    if not settings.qdrant_collection_name:
        raise RuntimeError("QDRANT_COLLECTION_NAME is not configured")
    client = get_qdrant_client()
    await client.get_collections()
    await ensure_rag_collection(client)
    await client.get_collection(settings.qdrant_collection_name)
    if settings.semantic_cache_enabled:
        from app.api.dependencies import get_semantic_cache

        await get_semantic_cache().ensure_collection()


async def _check_neo4j() -> None:
    if not settings.neo4j_enabled:
        raise HealthCheckSkipped("NEO4J_ENABLED is false")
    from app.services.graph_rag_service import get_neo4j_driver

    await get_neo4j_driver().verify_connectivity()


async def _check_document_parsers() -> None:
    from app.documents.ingestion import LocalDocumentTextExtractor

    # Import optional parsers during startup so missing deployment packages are
    # reported before an uploaded document reaches a background job.
    import docx  # noqa: F401
    import openpyxl  # noqa: F401
    import pptx  # noqa: F401
    import pypdf  # noqa: F401
    LocalDocumentTextExtractor()


async def _check_unstructured_api() -> None:
    """Check the configured Unstructured Transform v2 API and key without parsing a file."""
    if not settings.unstructured_api_key:
        raise HealthCheckSkipped(
            "UNSTRUCTURED_API_KEY is not set; remote document extraction is disabled"
        )

    # GET the authenticated v2 jobs resource; this validates the key without
    # uploading a document or creating a billable parse job.
    base_url = settings.unstructured_api_url.rstrip("/")
    async with httpx.AsyncClient(timeout=8) as client:
        response = await client.get(
            f"{base_url}/api/v2/jobs",
            params={"limit": 1},
            headers={"unstructured-api-key": settings.unstructured_api_key},
        )
        response.raise_for_status()
        payload = response.json()
    if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
        raise RuntimeError("Unstructured Transform returned an invalid jobs response")


async def _check_redis() -> None:
    if not settings.redis_url:
        raise RuntimeError("REDIS_URL is not configured")
    from redis.asyncio import Redis

    client = Redis.from_url(settings.redis_url, socket_connect_timeout=5, socket_timeout=5)
    try:
        if not await client.ping():
            raise RuntimeError("Redis ping returned false")
    finally:
        await client.aclose()


async def _check_openai_embeddings() -> None:
    from app.services.embedding_service import get_openai_client

    response = await get_openai_client().embeddings.create(
        model=settings.embedding_model or "text-embedding-3-large",
        input="startup health check",
    )
    if not response.data or not response.data[0].embedding:
        raise RuntimeError("OpenAI returned no embedding")


async def _check_openai_chat() -> None:
    from app.services.llm_service import get_openai_client

    response = await get_openai_client().chat.completions.create(
        model=settings.openai_llm_model or "gpt-5.4-mini",
        messages=[{"role": "user", "content": "Reply with OK."}],
        # GPT reasoning tokens count against this limit; two tokens can be
        # exhausted before the model emits its short "OK" response.
        max_completion_tokens=64,
    )
    if not response.choices:
        raise RuntimeError("OpenAI returned no completion")


async def _check_jev() -> None:
    """Check Jev credentials and API availability without making a billable decision."""
    if settings.jev_provider == "openrouter":
        if not settings.openrouter_api_key:
            raise RuntimeError("OPENROUTER_API_KEY is not configured")
        # OpenRouter supports a free model-catalog probe. The TypeSafe SDK's
        # models.list() endpoint is incompatible with OpenRouter's response
        # schema, and a system_one probe would incur a billable inference.
        base_url = (settings.openrouter_base_url or "https://openrouter.ai/api").rstrip("/")
        async with httpx.AsyncClient(timeout=8) as client:
            response = await client.get(
                f"{base_url}/v1/models",
                params={"output_modalities": "decisions"},
                headers={"Authorization": f"Bearer {settings.openrouter_api_key}"},
            )
            response.raise_for_status()
            payload = response.json()
        if not isinstance(payload.get("data"), list) or not payload["data"]:
            raise RuntimeError("OpenRouter returned no decision-capable models")
        return
    if not settings.typesafe_api_key:
        raise RuntimeError("TYPESAFE_API_KEY is not configured for the TypeSafe provider")
    from typesafe_sdk import AsyncTypeSafeClient

    async with AsyncTypeSafeClient(
        api_key=settings.typesafe_api_key,
        model=(settings.jev_model or "jev-latest").removeprefix("~typesafe/"),
    ) as client:
        models = await client.models.list()
    if not models:
        raise RuntimeError("TypeSafe returned no available models")


async def _check_voyage() -> None:
    if not settings.reranker_enabled:
        raise RuntimeError("Reranker is disabled")
    if not settings.voyage_api_key:
        raise RuntimeError("VOYAGE_API_KEY is not configured")
    from app.services.reranker_service import get_reranker

    reranker = get_reranker()
    if reranker is None:
        raise RuntimeError("Voyage reranker could not be initialized")
    result = await reranker.arerank("startup health check", ["Health check document."], top_k=1)
    if not result:
        raise RuntimeError("Voyage reranker returned no result")


def _configured_checks() -> dict[str, Check]:
    checks: dict[str, Check] = {
        ("PostgreSQL App Database" if settings.database_provider == "postgres" else "Supabase REST API"):
            (_check_app_database if settings.database_provider == "postgres" else _check_supabase),
        "Qdrant Vector DB": _check_qdrant,
        "Redis Session/Queue": _check_redis,
        "OpenAI Embeddings API": _check_openai_embeddings,
        "OpenAI Chat API": _check_openai_chat,
        "Voyage Reranker API": _check_voyage,
        "Unstructured Transform v2": _check_unstructured_api,
        "Local Document Parsers": _check_document_parsers,
    }
    if settings.neo4j_enabled:
        checks["Neo4j GraphRAG"] = _check_neo4j
    # Both providers have non-billable availability probes. Jev remains
    # optional: the query router falls back to OpenAI if this provider is down.
    if (settings.jev_provider == "openrouter" and settings.openrouter_api_key) or (
        settings.jev_provider == "typesafe" and settings.typesafe_api_key
    ):
        checks["OpenRouter Jev API" if settings.jev_provider == "openrouter" else "TypeSafe Jev API"] = _check_jev
    return checks


async def run_startup_checks(checks: dict[str, Check] | None = None, *,
                            heading: str = "Startup") -> dict[str, Any]:
    """Run isolated probes and emit a compact, secret-safe health summary."""
    selected = checks if checks is not None else _configured_checks()
    results: dict[str, dict[str, Any]] = {}
    logger.info("\u256d\u2500 %s dependency checks \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500", heading)

    async def run_one(name: str, check: Check) -> tuple[str, dict[str, Any]]:
        started = time.perf_counter()
        try:
            await asyncio.wait_for(check(), timeout=20)
            return name, {"status": "healthy", "latency_ms": round((time.perf_counter() - started) * 1000, 1)}
        except HealthCheckSkipped as reason:
            return name, {
                "status": "skipped",
                "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                "reason": str(reason),
            }
        except Exception as error:
            return name, {
                "status": "unhealthy",
                "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                "error": f"{type(error).__name__}: {str(error)[:240]}",
            }

    outcomes = await asyncio.gather(*(run_one(name, check) for name, check in selected.items()))
    for name, result in outcomes:
        results[name] = result
        if result["status"] == "healthy":
            logger.info("\u2502 \u2705 %-27s healthy  (%sms)", name, result["latency_ms"])
        elif result["status"] == "skipped":
            logger.info("\u2502 \u23ed\ufe0f  %-27s skipped  (%s)", name, result["reason"])
        else:
            logger.error("\u2502 \u274c %-27s failed   (%sms) %s", name, result["latency_ms"], result["error"])

    healthy = sum(result["status"] == "healthy" for result in results.values())
    skipped = sum(result["status"] == "skipped" for result in results.values())
    total = len(results) - skipped
    status = "healthy" if healthy == total else "degraded"
    skipped_summary = f"; {skipped} skipped" if skipped else ""
    logger.info("\u2570\u2500 %s checks: %s/%s healthy%s; status=%s \u2500\u2500\u2500\u2500\u2500", heading, healthy, total, skipped_summary, status)
    return {"status": status, "healthy": healthy, "total": total, "skipped": skipped, "services": results}


async def _check_qdrant_read_only() -> None:
    from app.services.qdrant_service import get_qdrant_client

    if not settings.qdrant_collection_name:
        raise RuntimeError("QDRANT_COLLECTION_NAME is not configured")
    client = get_qdrant_client()
    await client.get_collections()
    await client.get_collection(settings.qdrant_collection_name)
    if settings.semantic_cache_enabled and not await client.collection_exists(settings.qdrant_cache_collection_name):
        raise RuntimeError("Semantic cache collection is missing")


async def _check_supabase_health_table() -> None:
    """Preserve the legacy health probe's configurable PostgREST table check."""
    from urllib.parse import quote

    base_url = (settings.supabase_url or settings.next_public_supabase_url or "").rstrip("/")
    key = settings.supabase_key or settings.supabase_anon_key or settings.next_public_supabase_anon_key
    table = os.getenv("SUPABASE_HEALTH_TABLE", "file_job").strip()
    if not table:
        raise RuntimeError("SUPABASE_HEALTH_TABLE is empty")
    if not base_url or not key:
        raise RuntimeError("SUPABASE_URL and a Supabase API key are required")
    async with httpx.AsyncClient(timeout=8) as client:
        response = await client.get(
            f"{base_url}/rest/v1/{quote(table, safe='')}",
            params={"select": "id", "limit": "1"},
            headers={"apikey": key, "Authorization": f"Bearer {key}"},
        )
        response.raise_for_status()


async def run_core_dependency_checks() -> dict[str, Any]:
    """Live, no-LLM-cost probes retained for the legacy /health/deps endpoint."""
    database_check = _check_app_database if settings.database_provider == "postgres" else _check_supabase_health_table
    database_name = "PostgreSQL" if settings.database_provider == "postgres" else "Supabase REST"
    report = await run_startup_checks({
        database_name: database_check,
        "Qdrant": _check_qdrant_read_only,
        "Redis": _check_redis,
    }, heading="Live")
    return {
        "status": "ok" if report["status"] == "healthy" else "degraded",
        "deps": {
            name.lower().replace(" rest", ""): {
                "ok": result["status"] == "healthy",
                "latency_ms": result["latency_ms"],
                **({"table": os.getenv("SUPABASE_HEALTH_TABLE", "file_job")}
                   if name == "Supabase REST" else {}),
                **({"error": result["error"]} if result.get("error") else {}),
            }
            for name, result in report["services"].items()
        },
    }
