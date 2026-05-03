import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from langchain_openai import OpenAIEmbeddings
from qdrant_client import QdrantClient
from qdrant_client.http.exceptions import UnexpectedResponse
from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    MatchValue,
    PointStruct,
    VectorParams,
)


logger = logging.getLogger(__name__)


_SPACE_RE = re.compile(r"\s+")
_PUNCT_EDGE_RE = re.compile(r"^[\s\.\,\!\?\:\;\-\_]+|[\s\.\,\!\?\:\;\-\_]+$")
_PUNCT_MULT_RE = re.compile(r"[\!\?]{2,}")


def normalize_query(text: str) -> str:
    """
    Deterministic, conservative normalizer:
    - trim
    - lowercase
    - collapse whitespace
    - remove repeated ?/! and edge punctuation
    """
    if not isinstance(text, str):
        return ""
    s = text.strip().lower()
    s = _PUNCT_MULT_RE.sub("?", s)
    s = _PUNCT_EDGE_RE.sub("", s)
    s = _SPACE_RE.sub(" ", s).strip()
    return s


def is_cacheable_answer(answer: Optional[str]) -> bool:
    if not isinstance(answer, str):
        return False
    a = answer.strip()
    if not a:
        return False

    # Very short answers are usually low-signal for semantic cache.
    if len(a) < int(os.getenv("SEMANTIC_CACHE_MIN_ANSWER_CHARS", "30")):
        return False

    lowered = a.lower()
    bad_markers = [
        "i don't know",
        "i do not know",
        "not enough information",
        "sorry",
        "encountered an error",
        "something went wrong",
        "temporary",
        "try again",
        "unable to",
        "can't help with that",
        "cannot help with that",
    ]
    if any(m in lowered for m in bad_markers):
        return False

    return True


class SemanticCacheService:
    def __init__(self):
        self.enabled = os.getenv("SEMANTIC_CACHE_ENABLED", "true").lower() in ("1", "true", "yes", "on")

        self.qdrant_url = os.getenv("QDRANT_URL")
        self.qdrant_api_key = os.getenv("QDRANT_API_KEY")
        if not self.qdrant_url or not self.qdrant_api_key:
            raise ValueError("QDRANT_URL and QDRANT_API_KEY must be set for semantic cache.")

        self.collection_name = os.getenv("SEMANTIC_CACHE_COLLECTION", "semantic_cache")
        self.embedding_model = os.getenv("EMBEDDING_MODEL", "text-embedding-3-large")
        self.embedding_dimension = int(os.getenv("EMBEDDING_DIMENSION", "3072"))

        self.score_threshold = float(os.getenv("SEMANTIC_CACHE_SCORE_THRESHOLD", "0.90"))
        self.top_k = int(os.getenv("SEMANTIC_CACHE_TOP_K", "3"))
        self.scope = os.getenv("SEMANTIC_CACHE_SCOPE", "global").lower()  # global|user

        self.client = QdrantClient(url=self.qdrant_url, api_key=self.qdrant_api_key, timeout=30.0)
        self.embeddings = OpenAIEmbeddings(model=self.embedding_model, max_retries=3)

        self._ensure_collection()

    def _ensure_collection(self) -> None:
        try:
            if self.client.collection_exists(self.collection_name):
                return
            logger.info(
                "Semantic cache collection missing; creating collection=%s dim=%s",
                self.collection_name,
                self.embedding_dimension,
            )
            self.client.create_collection(
                collection_name=self.collection_name,
                vectors_config=VectorParams(size=self.embedding_dimension, distance=Distance.COSINE),
                on_disk_payload=True,
            )
        except UnexpectedResponse as e:
            logger.error("Qdrant error ensuring semantic cache collection: %s", e)
            raise

    def _embed(self, text: str) -> list[float]:
        t = (text or "").strip()
        if not t:
            raise ValueError("Cannot embed empty text.")
        vec = self.embeddings.embed_query(t)
        if not isinstance(vec, list) or not vec:
            raise ValueError("Embedding provider returned empty vector.")
        if len(vec) != self.embedding_dimension:
            raise ValueError(
                f"Embedding dimension mismatch: got {len(vec)} expected {self.embedding_dimension}."
            )
        return vec

    def build_payload(self, row: Dict[str, Any], normalized: str) -> Dict[str, Any]:
        metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        payload = {
            "source": "supabase.cached_quries",
            "cached_query_id": str(row.get("id")),
            "query": row.get("query"),
            "normalized_query": normalized,
            "answer": row.get("answer"),
            "user_id": row.get("created_by"),
            "session_id": row.get("session_id") or metadata.get("session_id"),
            "model_name": row.get("model_name") or metadata.get("model_name"),
            "source_type": row.get("source_type") or metadata.get("source_type"),
            "created_at": row.get("created_at"),
        }
        # Keep payload reasonably sized; Qdrant can store large payloads but we avoid surprises.
        if isinstance(payload.get("answer"), str) and len(payload["answer"]) > 20_000:
            payload["answer"] = payload["answer"][:20_000] + "…"
        if isinstance(payload.get("query"), str) and len(payload["query"]) > 2_000:
            payload["query"] = payload["query"][:2_000] + "…"
        return payload

    def upsert_cached_query_point(self, row: Dict[str, Any], normalized: str) -> None:
        point_id = str(row.get("id"))
        vector = self._embed(normalized)
        payload = self.build_payload(row, normalized)
        self.client.upsert(
            collection_name=self.collection_name,
            points=[PointStruct(id=point_id, vector=vector, payload=payload)],
            wait=True,
        )

    def lookup(self, query: str, user_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """
        Returns payload + score on hit, else None. Qdrant errors are treated as cache misses.
        """
        if not self.enabled:
            return None
        normalized = normalize_query(query)
        if not normalized:
            return None

        try:
            vector = self._embed(normalized)

            qfilter = None
            if self.scope == "user" and user_id:
                qfilter = Filter(
                    must=[FieldCondition(key="user_id", match=MatchValue(value=user_id))]
                )

            results = self.client.search(
                collection_name=self.collection_name,
                query_vector=vector,
                limit=max(1, self.top_k),
                with_payload=True,
                query_filter=qfilter,
            )

            if not results:
                return None

            top = results[0]
            score = getattr(top, "score", None)
            payload = getattr(top, "payload", None)
            if score is None or payload is None:
                return None

            if float(score) < self.score_threshold:
                return None

            return {"score": float(score), "payload": payload}
        except Exception:
            logger.exception("Semantic cache lookup failed; treating as miss")
            return None

    def vectorize_row_if_needed(self, row: Dict[str, Any]) -> Dict[str, Any]:
        """
        Vectorize and upsert a cached_quries row. This only performs Qdrant upsert.
        Supabase status updates are handled by the caller (webhook service) so it can be idempotent.
        """
        row_id = row.get("id")
        if not row_id:
            return {"status": "skipped", "reason": "missing_id"}

        if bool(row.get("is_vectorized")):
            return {"status": "skipped", "reason": "already_vectorized"}

        query = row.get("query")
        answer = row.get("answer")

        if not isinstance(query, str) or not query.strip():
            return {"status": "skipped", "reason": "missing_query"}

        if not is_cacheable_answer(answer):
            return {"status": "skipped", "reason": "answer_not_cacheable"}

        # Always compute normalization from query so we don't persist stale/unclean values
        # (e.g. trailing punctuation) even if normalized_query was pre-filled.
        normalized = normalize_query(query)

        if not normalized:
            return {"status": "skipped", "reason": "normalized_empty"}

        logger.info("Vectorizing cached_quries row id=%s qlen=%s", row_id, len(query))
        self.upsert_cached_query_point(row, normalized)
        logger.info("Qdrant upsert completed for cached_quries id=%s collection=%s", row_id, self.collection_name)

        return {"status": "vectorized", "id": str(row_id), "normalized_query": normalized}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()
