import asyncio
import logging
import time
import uuid
from collections import OrderedDict
from typing import Any

from qdrant_client.http import models

from app.schemas.cache import CacheCheckResult
from app.core.config import settings
from app.services.embedding_service import embed_query
from app.services.qdrant_service import get_qdrant_client

logger = logging.getLogger("uvicorn")


class SemanticCache:
    """
    Qdrant-backed semantic cache.

    It stores:
    - query embedding as vector
    - answer and metadata as payload

    On lookup:
    - embeds incoming query
    - searches cache collection
    - returns cached answer if similarity score >= threshold
    """

    def __init__(
        self,
        collection_name: str | None = None,
        similarity_threshold: float | None = None,
        top_k: int | None = None,
    ):
        self.collection_name = (
            collection_name
            or settings.qdrant_cache_collection_name
            or "semantic_cache"
        )

        self.similarity_threshold = (
            similarity_threshold
            if similarity_threshold is not None
            else settings.semantic_cache_similarity_threshold
        )

        self.top_k = (
            top_k
            if top_k is not None
            else settings.semantic_cache_top_k
        )
        self._collection_ready = False
        self._collection_lock = asyncio.Lock()
        self._exact_hits: OrderedDict[tuple[str, str, str], tuple[float, dict[str, Any]]] = OrderedDict()

    def _hit_key(self, user_id: str, query: str, filters: dict[str, Any] | None) -> tuple[str, str, str]:
        return (user_id, query, str((filters or {}).get("prompt_revision") or ""))

    def _remember_hit(self, key: tuple[str, str, str], result: dict[str, Any]) -> None:
        expires_at = result.get("metadata", {}).get("expires_at")
        ttl = 30.0
        if expires_at is not None:
            try:
                ttl = min(ttl, float(expires_at) - time.time())
            except (TypeError, ValueError):
                return
        if ttl <= 0:
            return
        self._exact_hits[key] = (time.monotonic() + ttl, result)
        self._exact_hits.move_to_end(key)
        if len(self._exact_hits) > 512:
            self._exact_hits.popitem(last=False)

    async def ensure_collection(self) -> None:
        """
        Create cache collection if it does not exist.
        Safe to call on startup or before first use.
        """
        if self._collection_ready:
            return

        async with self._collection_lock:
            if self._collection_ready:
                return
            await self._ensure_collection_once()
            self._collection_ready = True

    async def _ensure_collection_once(self) -> None:
        client = get_qdrant_client()

        existing = await client.collection_exists(
            collection_name=self.collection_name,
        )

        if not existing:
            await client.create_collection(
                collection_name=self.collection_name,
                vectors_config=models.VectorParams(
                    size=settings.embedding_vector_size,
                    distance=models.Distance.COSINE,
                ),
            )

        # Filtered lookups require an indexed payload field. Creating the index
        # is idempotent, so this also repairs collections created before the
        # user-scoped cache filter was introduced.
        await client.create_payload_index(
            collection_name=self.collection_name,
            field_name="user_id",
            field_schema=models.PayloadSchemaType.KEYWORD,
            wait=True,
        )
        await client.create_payload_index(
            collection_name=self.collection_name,
            field_name="prompt_revision",
            field_schema=models.PayloadSchemaType.KEYWORD,
            wait=True,
        )
        await client.create_payload_index(
            collection_name=self.collection_name,
            field_name="cache_scope",
            field_schema=models.PayloadSchemaType.KEYWORD,
            wait=True,
        )
        for field_name in ("source", "cached_query_id"):
            await client.create_payload_index(
                collection_name=self.collection_name,
                field_name=field_name,
                field_schema=models.PayloadSchemaType.KEYWORD,
                wait=True,
            )

    async def lookup(
        self,
        query: str,
        *,
        user_id: str | None = None,
        session_id: str | None = None,
        filters: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """
        Return cached answer if a semantically similar query exists.

        Returns:
            {
                "answer": str,
                "score": float,
                "cached_query": str,
                "metadata": dict
            }
        or None.
        """
        if not settings.semantic_cache_enabled:
            return None

        # Cached answers must never leak across users, even if a caller forgets
        # to pass an authenticated identity.
        if not user_id:
            return None

        normalized_query = self._normalize_query(query)
        if not normalized_query:
            return None

        hit_key = self._hit_key(user_id, normalized_query, filters)
        remembered = self._exact_hits.get(hit_key)
        if remembered:
            if remembered[0] > time.monotonic():
                self._exact_hits.move_to_end(hit_key)
                return remembered[1]
            del self._exact_hits[hit_key]

        await self.ensure_collection()

        query_vector = await embed_query(normalized_query)

        # Generated answers remain private to their owner and prompt revision.
        # Staff-curated cached_quries rows are explicitly marked global and are
        # safe to reuse across students, including academic FAQ queries.
        qdrant_filter = self._build_lookup_filter(user_id=user_id, filters=filters)

        client = get_qdrant_client()

        result = await client.query_points(
            collection_name=self.collection_name,
            query=query_vector,
            limit=self.top_k,
            query_filter=qdrant_filter,
            with_payload=True,
            with_vectors=False,
        )

        if not result.points:
            logger.info(
                "Semantic cache MISS: no candidates user_id=%s session_id=%s",
                user_id,
                session_id,
            )
            return None

        best = result.points[0]
        payload = best.payload or {}
        score = float(best.score or 0.0)

        if score < self.similarity_threshold:
            logger.info(
                "Semantic cache candidate below threshold: score=%.6f threshold=%.6f user_id=%s session_id=%s cached_query_chars=%s cached_query_id=%s source=%s",
                score,
                self.similarity_threshold,
                user_id,
                session_id,
                len(str(payload.get("normalized_query") or payload.get("query") or "")),
                payload.get("cached_query_id"),
                payload.get("source"),
            )
            return None

        if self._is_expired(payload):
            logger.info(
                "Semantic cache candidate expired: score=%.6f user_id=%s session_id=%s",
                score,
                user_id,
                session_id,
            )
            return None

        answer = payload.get("answer")
        if not answer:
            logger.info(
                "Semantic cache candidate missing answer: score=%.6f user_id=%s session_id=%s cached_query_chars=%s cached_query_id=%s source=%s",
                score,
                user_id,
                session_id,
                len(str(payload.get("normalized_query") or payload.get("query") or "")),
                payload.get("cached_query_id"),
                payload.get("source"),
            )
            return None

        logger.info(
            "Semantic cache HIT: score=%.6f user_id=%s session_id=%s cached_query_chars=%s answer_chars=%s cached_query_id=%s source=%s",
            score,
            user_id,
            session_id,
            len(str(payload.get("normalized_query") or payload.get("query") or "")),
            len(str(answer)),
            payload.get("cached_query_id"),
            payload.get("source"),
        )

        result = {
            "answer": answer,
            "score": score,
            "cached_query": payload.get("normalized_query") or payload.get("query"),
            "metadata": payload,
        }
        self._remember_hit(hit_key, result)
        return result

    async def store(
        self,
        query: str,
        answer: str,
        *,
        user_id: str | None = None,
        session_id: str | None = None,
        sources: list[dict[str, Any]] | None = None,
        extra_payload: dict[str, Any] | None = None,
    ) -> str:
        """
        Store generated answer in semantic cache.
        Returns Qdrant point id.
        """
        if not settings.semantic_cache_enabled:
            logger.info("⏭️ session_id=%s stage=semantic_cache_store status=skipped reason=cache_disabled",
                        session_id or "unknown")
            return ""

        if not user_id:
            logger.warning("⏭️ session_id=%s stage=semantic_cache_store status=skipped reason=missing_authenticated_user",
                           session_id or "unknown")
            return ""

        normalized_query = self._normalize_query(query)
        normalized_answer = (answer or "").strip()

        if not normalized_query or not normalized_answer:
            logger.info("⏭️ session_id=%s stage=semantic_cache_store status=skipped reason=empty_query_or_answer",
                        session_id or "unknown")
            return ""

        store_started = time.perf_counter()
        logger.info("🔄 session_id=%s stage=semantic_cache_store_write status=started collection=%s query_chars=%s answer_chars=%s",
                    session_id or "unknown", self.collection_name,
                    len(normalized_query), len(normalized_answer))
        await self.ensure_collection()

        vector = await embed_query(normalized_query)

        now = int(time.time())
        expires_at = None

        if settings.semantic_cache_ttl_seconds:
            expires_at = now + int(settings.semantic_cache_ttl_seconds)

        point_id = str(uuid.uuid4())

        payload: dict[str, Any] = {
            "query": normalized_query,
            "answer": normalized_answer,
            "user_id": user_id,
            "session_id": session_id,
            "sources": sources or [],
            "created_at": now,
            "expires_at": expires_at,
        }

        if extra_payload:
            payload.update(extra_payload)

        client = get_qdrant_client()

        await client.upsert(
            collection_name=self.collection_name,
            points=[
                models.PointStruct(
                    id=point_id,
                    vector=vector,
                    payload=payload,
                )
            ],
        )

        logger.info("✅ session_id=%s stage=semantic_cache_store_write status=stored collection=%s point_id=%s elapsed_s=%.3f",
                    session_id or "unknown", self.collection_name, point_id,
                    time.perf_counter() - store_started)

        return point_id

    async def store_curated(
        self, query: str, answer: str, *, cached_query_id: str,
    ) -> str:
        """Upsert a staff-curated FAQ as a shared semantic cache entry."""
        normalized_query = self._normalize_query(query)
        normalized_answer = (answer or "").strip()
        if not normalized_query or not normalized_answer:
            raise ValueError("Curated cache rows require a query and answer")
        point_id = str(uuid.UUID(str(cached_query_id)))
        await self.ensure_collection()
        vector = await embed_query(normalized_query)
        payload = {
            "query": normalized_query,
            "normalized_query": normalized_query,
            "answer": normalized_answer,
            "user_id": "",
            "session_id": None,
            "sources": [],
            "created_at": int(time.time()),
            "expires_at": None,
            "cache_scope": "global",
            "cached_query_id": str(cached_query_id),
            "source": "supabase.cached_quries",
        }
        await get_qdrant_client().upsert(
            collection_name=self.collection_name,
            points=[models.PointStruct(id=point_id, vector=vector, payload=payload)],
            wait=True,
        )
        return point_id

    async def invalidate_for_user(self, user_id: str) -> None:
        """
        Delete cache points for one user.
        Useful later when documents/user permissions change.
        """
        if not user_id:
            return

        for key in list(self._exact_hits):
            if key[0] == user_id:
                del self._exact_hits[key]

        await self.ensure_collection()

        client = get_qdrant_client()

        await client.delete(
            collection_name=self.collection_name,
            points_selector=models.FilterSelector(
                filter=models.Filter(
                    must=[
                        models.FieldCondition(
                            key="user_id",
                            match=models.MatchValue(value=user_id),
                        )
                    ]
                )
            ),
        )

    def _build_filter(
        self,
        *,
        user_id: str | None = None,
        filters: dict[str, Any] | None = None,
    ) -> models.Filter | None:
        must: list[models.Condition] = []

        if user_id:
            must.append(
                models.FieldCondition(
                    key="user_id",
                    match=models.MatchValue(value=user_id),
                )
            )

        if filters:
            for key, value in filters.items():
                if value is None:
                    continue

                must.append(
                    models.FieldCondition(
                        key=key,
                        match=models.MatchValue(value=value),
                    )
                )

        if not must:
            return None

        return models.Filter(must=must)

    def _build_lookup_filter(
        self,
        *,
        user_id: str,
        filters: dict[str, Any] | None = None,
    ) -> models.Filter:
        user_conditions: list[models.Condition] = [
            models.FieldCondition(key="user_id", match=models.MatchValue(value=user_id))
        ]
        for key, value in (filters or {}).items():
            if value is not None:
                user_conditions.append(
                    models.FieldCondition(key=key, match=models.MatchValue(value=value))
                )
        return models.Filter(should=[
            models.Filter(must=user_conditions),
            models.Filter(must=[models.FieldCondition(
                key="cache_scope", match=models.MatchValue(value="global")
            )]),
        ])

    def _is_expired(self, payload: dict[str, Any]) -> bool:
        expires_at = payload.get("expires_at")

        if expires_at is None:
            return False

        try:
            return int(expires_at) <= int(time.time())
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _normalize_query(query: str) -> str:
        return " ".join((query or "").strip().lower().split())
    

def _preview_text(text: str, *, max_chars: int = 2000) -> str:
    cleaned = (text or "").replace("\r\n", "\n").strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return f"{cleaned[:max_chars]}… [truncated, {len(cleaned)} chars]"



async def check_semantic_cache(
    semantic_cache: "SemanticCache",
    query: str,
    *,
    user_id: str | None = None,
    session_id: str | None = None,
    filters: dict[str, Any] | None = None,
) -> CacheCheckResult:
    """
    Checks Qdrant semantic cache for a similar previous query.

    Use this inside chat_stream_service.py before retrieval/generation.
    """

    if not query or not query.strip() or not user_id:
        return CacheCheckResult(cache_hit=False)

    cached = await semantic_cache.lookup(
        query=query,
        user_id=user_id,
        session_id=session_id,
        filters=filters,
    )

    if not cached:
        return CacheCheckResult(cache_hit=False)

    answer = cached.get("answer")
    metadata = cached.get("metadata") or {}
    sources = metadata.get("sources") or []

    if not answer:
        return CacheCheckResult(cache_hit=False)

    return CacheCheckResult(
        cache_hit=True,
        answer=answer,
        score=cached.get("score"),
        cached_query=cached.get("cached_query"),
        sources=sources,
        metadata=metadata,
    )
