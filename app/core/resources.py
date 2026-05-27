import os
from functools import lru_cache

import httpx
import redis.asyncio as redis
from langchain_openai import ChatOpenAI

from app.core.bootstrap import bootstrap
from app.services.qdrant_client2 import VectorStoreService
from app.services.semantic_cache import SemanticCacheService
from app.services.supabase_client import SupabaseClient


bootstrap()


@lru_cache(maxsize=1)
def get_supabase() -> SupabaseClient:
    return SupabaseClient()


@lru_cache(maxsize=1)
def get_vector_store() -> VectorStoreService:
    # Keep defaults configurable via env inside VectorStoreService; override only when needed.
    return VectorStoreService(collection_name=os.getenv("QDRANT_COLLECTION") or "my-collection")


@lru_cache(maxsize=1)
def get_semantic_cache() -> SemanticCacheService:
    return SemanticCacheService()


@lru_cache(maxsize=1)
def get_http_client() -> httpx.AsyncClient:
    timeout = float(os.getenv("HTTP_CLIENT_TIMEOUT_SECONDS", "30"))
    limits = httpx.Limits(
        max_connections=int(os.getenv("HTTP_CLIENT_MAX_CONNECTIONS", "50")),
        max_keepalive_connections=int(os.getenv("HTTP_CLIENT_MAX_KEEPALIVE", "20")),
    )
    return httpx.AsyncClient(timeout=timeout, limits=limits)


async def aclose_http_client() -> None:
    if get_http_client.cache_info().currsize == 0:
        return
    client = get_http_client()
    await client.aclose()


@lru_cache(maxsize=1)
def get_redis() -> "redis.Redis":
    redis_url = os.getenv("REDIS_URL")
    if not redis_url:
        raise ValueError("REDIS_URL must be set in the environment.")
    return redis.from_url(redis_url, decode_responses=True)


async def aclose_redis() -> None:
    if get_redis.cache_info().currsize == 0:
        return
    r = get_redis()
    await r.close()


@lru_cache(maxsize=1)
def get_rag_llm() -> ChatOpenAI:
    """
    Shared LLM client for chunk summarisation/enrichment.
    Cached per-process to avoid redundant initialisation.
    """
    model = os.getenv("RAG_ROUTER_MODEL", "gpt-5-nano")
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise ValueError("OPENAI_API_KEY must be set in the environment.")
    return ChatOpenAI(model=model, temperature=0, api_key=api_key)
