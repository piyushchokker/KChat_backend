import asyncio
import logging
import time
from functools import lru_cache
from typing import Any

import voyageai

from app.core.config import settings
from app.observability import current_context
from app.observability.pricing import RATE_CARD_VERSION, estimate_token_cost

logger = logging.getLogger("uvicorn")


class VoyageReranker:
    """
    Production reranker using Voyage AI.

    Keeps the same output shape as your previous local reranker:

    [
        {
            "index": int,
            "score": float,
            "text": str,
            "rank": int,
        }
    ]
    """

    def __init__(
        self,
        *,
        api_key: str,
        model_name: str = "rerank-2.5-lite",
        max_candidates: int = 40,
    ) -> None:
        if not api_key:
            raise ValueError("VOYAGE_API_KEY is missing.")

        self.model_name = model_name
        self.max_candidates = max_candidates
        self.client = voyageai.Client(api_key=api_key)

        logger.info(
            "Voyage reranker initialized: model=%s max_candidates=%s",
            self.model_name,
            self.max_candidates,
        )

    def rerank(
        self,
        query: str,
        documents: list[str],
        top_k: int = 5,
    ) -> list[dict[str, Any]]:
        query = (query or "").strip()

        if not query:
            return []

        if not documents:
            return []

        clean_documents: list[str] = []
        original_indices: list[int] = []

        for index, document in enumerate(documents):
            if isinstance(document, str) and document.strip():
                clean_documents.append(document.strip())
                original_indices.append(index)

        if not clean_documents:
            return []

        clean_documents = clean_documents[: self.max_candidates]
        original_indices = original_indices[: self.max_candidates]

        final_top_k = max(1, min(top_k, len(clean_documents)))

        started = time.perf_counter()

        response = self.client.rerank(
            query=query,
            documents=clean_documents,
            model=self.model_name,
            top_k=final_top_k,
            truncation=True,
        )

        elapsed = time.perf_counter() - started
        recorder = current_context()
        if recorder:
            usage = getattr(response, "usage", None)
            usage_tokens = getattr(response, "total_tokens", None) or getattr(usage, "total_tokens", None)
            used_estimate = usage_tokens is None
            processed_tokens = int(usage_tokens) if usage_tokens is not None else max(
                1, ((len(query) + 3) // 4) * len(clean_documents)
                + sum((len(document) + 3) // 4 for document in clean_documents)
            )
            cost = estimate_token_cost("voyage", self.model_name, processed_tokens, 0)
            recorder.record("reranker.rerank", duration_ms=elapsed * 1000,
                            provider="voyage", model=self.model_name,
                            input_tokens=processed_tokens, output_tokens=0,
                            units=processed_tokens, unit_type="tokens",
                            cost_usd=cost,
                            cost_status="estimated" if cost is not None else "unknown",
                            rate_card_version=RATE_CARD_VERSION,
                            token_estimation="characters_divided_by_4" if used_estimate else "provider_usage",
                            document_count=len(clean_documents), requested_top_k=final_top_k)

        ranked: list[dict[str, Any]] = []

        for rank, item in enumerate(response.results, start=1):
            local_index = int(item.index)
            original_index = original_indices[local_index]

            ranked.append(
                {
                    "index": original_index,
                    "score": float(item.relevance_score),
                    "text": clean_documents[local_index],
                    "rank": rank,
                }
            )

        logger.info(
            "Voyage rerank complete: model=%s docs=%s top_k=%s elapsed=%.3fs",
            self.model_name,
            len(clean_documents),
            final_top_k,
            elapsed,
        )

        return ranked

    async def arerank(
        self,
        query: str,
        documents: list[str],
        top_k: int = 5,
    ) -> list[dict[str, Any]]:
        timeout = float(getattr(settings, "reranker_timeout_seconds", 12))

        try:
            return await asyncio.wait_for(
                asyncio.to_thread(
                    self.rerank,
                    query,
                    documents,
                    top_k,
                ),
                timeout=timeout,
            )

        except asyncio.TimeoutError:
            recorder = current_context()
            if recorder:
                recorder.record("reranker.rerank", status="error", provider="voyage",
                                model=self.model_name, cost_status="unknown",
                                failure_type="timeout", document_count=len(documents))
            logger.warning(
                "Voyage reranker timed out after %ss; falling back to retrieval order.",
                timeout,
            )
            return []

        except Exception as error:
            recorder = current_context()
            if recorder:
                recorder.record("reranker.rerank", status="error", provider="voyage",
                                model=self.model_name, cost_status="unknown",
                                failure_type=type(error).__name__, document_count=len(documents))
            logger.exception("Voyage reranker failed; falling back to retrieval order.")
            return []


@lru_cache(maxsize=1)
def get_reranker() -> VoyageReranker | None:
    """
    Cached singleton Voyage reranker.

    This replaces:
    - _RERANKER_LOCK
    - _RERANKER_INSTANCE
    - get_reranker_async()
    - preload_reranker()
    - HuggingFace warmup
    """

    try:
        api_key = settings.voyage_api_key
        model_name = getattr(settings, "voyage_rerank_model", "rerank-2.5-lite")
        max_candidates = int(getattr(settings, "reranker_max_candidates", 40))

        return VoyageReranker(
            api_key=api_key,
            model_name=model_name,
            max_candidates=max_candidates,
        )

    except Exception:
        logger.exception("Failed to initialize Voyage reranker.")
        return None


async def rerank_chunks(
    query: str,
    chunks: list[dict[str, Any]],
    top_k: int | None = None,
) -> list[dict[str, Any]]:
    final_top_k = top_k or settings.reranker_top_k
    recorder = current_context()

    if not chunks:
        if recorder:
            recorder.record("reranker.skipped", status="skipped", reason="no_candidates", cost_usd=0,
                            cost_status="measured")
        return []

    if not settings.reranker_enabled:
        if recorder:
            recorder.record("reranker.skipped", status="skipped", reason="disabled", cost_usd=0,
                            cost_status="measured")
        return chunks[:final_top_k]

    reranker = get_reranker()

    if reranker is None:
        if recorder:
            recorder.record("reranker.skipped", status="skipped", reason="unavailable",
                            cost_usd=0, cost_status="measured")
        logger.warning("Reranker unavailable; falling back to retrieval order.")
        return chunks[:final_top_k]

    documents: list[str] = []
    valid_chunk_indices: list[int] = []

    for index, chunk in enumerate(chunks):
        text = _chunk_to_text(chunk)

        if text:
            documents.append(text)
            valid_chunk_indices.append(index)

    if not documents:
        if recorder:
            recorder.record("reranker.skipped", status="skipped", reason="no_rerankable_text",
                            cost_usd=0, cost_status="measured")
        logger.warning("No valid rerank text found; falling back to retrieval order.")
        return chunks[:final_top_k]

    ranked = await reranker.arerank(
        query=query,
        documents=documents,
        top_k=final_top_k,
    )

    if not ranked:
        return chunks[:final_top_k]

    reranked_chunks: list[dict[str, Any]] = []

    for item in ranked:
        document_index = int(item["index"])
        chunk_index = valid_chunk_indices[document_index]

        base = chunks[chunk_index]
        updated = dict(base)

        base_meta = updated.get("metadata")
        if not isinstance(base_meta, dict):
            base_meta = {}

        updated["metadata"] = {
            **base_meta,
            "reranker_provider": "voyage",
            "reranker_model": reranker.model_name,
            "reranker_score": float(item["score"]),
            "reranker_rank": int(item["rank"]),
            "retrieval_score": float(base.get("score") or 0.0),
        }

        # Important:
        # Replace score with reranker score so later sorting uses reranked order.
        updated["score"] = float(item["score"])

        reranked_chunks.append(updated)

    return reranked_chunks


def _chunk_to_text(chunk: dict[str, Any]) -> str:
    """
    Convert a retrieved chunk into reranker input text.

    Important:
    - Send text/table/summary.
    - Do not send image_base64.
    - Keep fallback_text safe.
    """

    if not isinstance(chunk, dict):
        return ""

    meta = chunk.get("metadata")
    if not isinstance(meta, dict):
        meta = {}

    parts: list[str] = []

    page_content = chunk.get("page_content")
    if isinstance(page_content, str) and page_content.strip():
        return page_content.strip()

    metadata_fields = [meta.get("raw_text"), meta.get("table_html")]


    for value in metadata_fields :
        if isinstance(value, str) and value.strip():
            parts.append(value.strip())

    # Deduplicate while preserving order
    seen: set[str] = set()
    unique_parts: list[str] = []

    for part in parts:
        if part not in seen:
            seen.add(part)
            unique_parts.append(part)

    return "\n\n".join(unique_parts).strip()


async def preload_reranker(*, timeout_seconds: float | None = None) -> bool:
    """
    Voyage API does not need model preload.

    This function is kept only so your app does not break
    if startup code is already calling preload_reranker().
    """

    if not settings.reranker_enabled:
        logger.info("Voyage reranker preload skipped because reranker is disabled.")
        return False

    reranker = get_reranker()

    if reranker is None:
        logger.warning("Voyage reranker preload failed.")
        return False

    logger.info("Voyage reranker preload complete. No local model warmup required.")
    return True
