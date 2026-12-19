import logging
import hashlib
import re
import time
from typing import Any

from qdrant_client.http import models

from app.core.config import settings
from app.services.document_scope import allows_document, qdrant_document_filter
from app.services.embedding_service import embed_query
from app.services.qdrant_service import ensure_rag_collection, get_qdrant_client
from app.observability import current_context

logger = logging.getLogger("uvicorn")


def _pick_text(payload: dict[str, Any]) -> str:
    for key in ("page_content", "content", "text", "chunk", "answer"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _preview(text: str, max_chars: int = 2000) -> str:
    cleaned = (text or "").replace("\r\n", "\n").strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return f"{cleaned[:max_chars]}… [truncated, {len(cleaned)} chars]"


_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")


def _bm25_sparse_query_vector(text: str) -> models.SparseVector:
    """
    Build a sparse query vector for keyword retrieval (BM25-style).

    Important: token->index mapping must match ingestion.
    This implementation uses a deterministic hash (sha1 -> uint32).
    """
    tokens = _TOKEN_RE.findall((text or "").lower())
    freqs: dict[int, float] = {}

    for token in tokens:
        if len(token) < 2 or len(token) > 64:
            continue

        digest = hashlib.sha1(token.encode("utf-8")).digest()
        idx = int.from_bytes(digest[:4], byteorder="little", signed=False)
        freqs[idx] = freqs.get(idx, 0.0) + 1.0

    if not freqs:
        return models.SparseVector(indices=[], values=[])

    indices = sorted(freqs.keys())
    values = [float(freqs[i]) for i in indices]
    return models.SparseVector(indices=indices, values=values)


def _infer_vector_names(collection_info: Any) -> tuple[str | None, str | None]:
    dense_name: str | None = None
    sparse_name: str | None = None

    params = getattr(getattr(collection_info, "config", None), "params", None)

    vectors_cfg = getattr(params, "vectors", None)
    if isinstance(vectors_cfg, dict) and vectors_cfg:
        if settings.qdrant_dense_vector_name in vectors_cfg:
            dense_name = settings.qdrant_dense_vector_name
        elif "dense" in vectors_cfg:
            dense_name = "dense"
        else:
            dense_name = next(iter(vectors_cfg.keys()))

    sparse_vectors_cfg = getattr(params, "sparse_vectors", None)
    if isinstance(sparse_vectors_cfg, dict) and sparse_vectors_cfg:
        if settings.qdrant_sparse_vector_name in sparse_vectors_cfg:
            sparse_name = settings.qdrant_sparse_vector_name
        elif "sparse" in sparse_vectors_cfg:
            sparse_name = "sparse"
        else:
            sparse_name = next(iter(sparse_vectors_cfg.keys()))

    return dense_name, sparse_name


async def retrieve_top_chunks(
    query: str,
    *,
    top_k: int | None = None,
    school_code: str | None = None,
    course_code: str | None = None,
    query_vector: list[float] | None = None,
) -> list[dict[str, Any]]:
    """
    Retrieve top chunks from the collection configured by `QDRANT_COLLECTION_NAME`.

    Returns list of:
      { "score": float, "page_content": str, "metadata": dict, "payload": dict }
    """
    collection_name = settings.qdrant_collection_name
    if not collection_name:
        raise RuntimeError(
            "Qdrant collection name missing. Set QDRANT_COLLECTION_NAME."
        )

    normalized_query = " ".join((query or "").strip().split())
    if not normalized_query:
        return []

    limit = int(top_k or settings.retrieval_top_k or 5)
    scope_filter = qdrant_document_filter(school_code, course_code) if school_code and course_code else None
    client = get_qdrant_client()
    await ensure_rag_collection(client)
    embedding = query_vector if query_vector is not None else await embed_query(normalized_query)
    retrieval_started = time.perf_counter()

    dense_vector_name: str | None = None
    sparse_vector_name: str | None = None
    try:
        info = await client.get_collection(collection_name=collection_name)
        dense_vector_name, sparse_vector_name = _infer_vector_names(info)
    except Exception:
        logger.exception("Failed to inspect collection vectors; defaulting vector selection.")
        dense_vector_name = settings.qdrant_dense_vector_name or "dense"
        sparse_vector_name = settings.qdrant_sparse_vector_name or "sparse"

    retrieval_mode = (settings.retrieval_mode or "dense").strip().lower()

    if retrieval_mode == "hybrid" and sparse_vector_name:
        prefetch_k = int(
            settings.retrieval_hybrid_prefetch_k
            or getattr(settings, "retrieval_candidate_k", None)
            or (limit * 5)
        )

        sparse_query = _bm25_sparse_query_vector(normalized_query)

        # Hybrid search (dense + sparse) using Qdrant Query API + RRF fusion.
        result = await client.query_points(
            collection_name=collection_name,
            prefetch=[
                models.Prefetch(
                    query=sparse_query,
                    using=sparse_vector_name,
                    limit=prefetch_k,
                    filter=scope_filter,
                ),
                models.Prefetch(
                    query=embedding,
                    using=dense_vector_name or settings.qdrant_dense_vector_name,
                    limit=prefetch_k,
                    filter=scope_filter,
                ),
            ],
            query=models.FusionQuery(fusion=models.Fusion.RRF),
            limit=limit,
            query_filter=scope_filter,
            with_payload=True,
            with_vectors=False,
        )
    else:
        vector_name = dense_vector_name or settings.qdrant_dense_vector_name or "dense"

        # Dense-only search (named vectors).
        try:
            result = await client.query_points(
                collection_name=collection_name,
                query=embedding,
                using=vector_name,
                limit=limit,
                query_filter=scope_filter,
                with_payload=True,
                with_vectors=False,
            )
        except Exception:
            logger.exception(
                "Dense query failed (using=%s); retrying without vector selection.",
                vector_name,
            )
            result = await client.query_points(
                collection_name=collection_name,
                query=embedding,
                limit=limit,
                query_filter=scope_filter,
                with_payload=True,
                with_vectors=False,
            )

    chunks: list[dict[str, Any]] = []

    for idx, point in enumerate(result.points or []):
        payload = point.payload or {}
        text = _pick_text(payload)
        text_len = len(text or "")
        score = float(point.score or 0.0)
        metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
        if scope_filter is not None and not allows_document(metadata, school_code, course_code):
            continue

        chunks.append(
            {
                "rank": idx + 1,
                "score": score,
                "point_id": str(getattr(point, "id", "")) if getattr(point, "id", None) is not None else None,
                "text_len": text_len,
                "page_content": text,
                "metadata": metadata,
                "payload": payload,
            }
        )

        logger.debug(
            "RAG chunk %s/%s: score=%.6f id=%s title=%s chars=%s",
            idx + 1,
            limit,
            score,
            metadata.get("id") or payload.get("id"),
            metadata.get("title"),
            text_len,
        )

        if text_len > 1500:
            logger.warning(
                "Retrieved chunk exceeds 1500 chars: len=%s point_id=%s meta_id=%s",
                text_len,
                str(getattr(point, "id", "")),
                metadata.get("id") or payload.get("id"),
            )

    recorder = current_context()
    if recorder:
        recorder.record("vector.search", started=retrieval_started,
                        collection=collection_name, mode=retrieval_mode,
                        result_count=len(chunks))
    return chunks
