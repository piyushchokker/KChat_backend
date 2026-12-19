"""Tools available to the query routing agent."""

import asyncio
import hashlib
import json
import logging
from typing import Any

from langchain_core.tools import tool

from app.services.reranker_service import rerank_chunks
from app.services.retrieval_service import retrieve_top_chunks
from app.core.config import settings

logger = logging.getLogger(__name__)


def _merge_candidates(*groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge Qdrant/Neo4j chunks without duplicate copies of the same text."""
    merged: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for group in groups:
        for chunk in group:
            if not isinstance(chunk, dict):
                continue
            metadata = chunk.get("metadata") if isinstance(chunk.get("metadata"), dict) else {}
            text = str(chunk.get("page_content") or "").strip()
            if not text:
                continue
            identity = (
                str(metadata.get("document_id") or metadata.get("id") or ""),
                str(metadata.get("page_number") or ""),
                hashlib.sha1(text.encode("utf-8")).hexdigest(),
            )
            if identity in seen:
                continue
            seen.add(identity)
            merged.append(chunk)
    return merged


def _best_reranker_score(chunks: list[dict[str, Any]]) -> float | None:
    scores = []
    for chunk in chunks:
        metadata = chunk.get("metadata")
        if isinstance(metadata, dict) and metadata.get("reranker_score") is not None:
            try:
                scores.append(float(metadata["reranker_score"]))
            except (TypeError, ValueError):
                continue
    return max(scores) if scores else None


@tool("search_university_documents", description="Search university documents for verified information relevant to a query.")
async def rag_retrieval(search_query: str, school_code: str | None = None,
                        course_code: str | None = None) -> str:
    """Search Qdrant and Neo4j together, expanding graph evidence when weak."""
    try:
        from app.services.embedding_service import embed_query

        query_vector = await embed_query(search_query)
        qdrant_task = retrieve_top_chunks(
            search_query, top_k=25, school_code=school_code,
            course_code=course_code, query_vector=query_vector,
        )
        graph_task = None
        if settings.neo4j_enabled:
            from app.services.graph_rag_service import retrieve_graph_chunks
            graph_task = retrieve_graph_chunks(
                search_query, top_k=settings.neo4j_candidate_k,
                school_code=school_code, course_code=course_code,
                query_vector=query_vector, expand_relationships=False,
            )

        if graph_task:
            qdrant_result, graph_result = await asyncio.gather(
                qdrant_task, graph_task, return_exceptions=True,
            )
            qdrant_chunks = qdrant_result if isinstance(qdrant_result, list) else []
            graph_chunks = graph_result if isinstance(graph_result, list) else []
            if isinstance(qdrant_result, BaseException):
                logger.warning("Qdrant retrieval failed (%s)", type(qdrant_result).__name__)
            if isinstance(graph_result, BaseException):
                logger.warning("Neo4j seed retrieval failed (%s)", type(graph_result).__name__)
        else:
            qdrant_result = await qdrant_task
            qdrant_chunks = qdrant_result if isinstance(qdrant_result, list) else []
            graph_chunks = []

        initial_candidates = _merge_candidates(qdrant_chunks, graph_chunks)
        initially_ranked = await rerank_chunks(search_query, initial_candidates, top_k=10)
        confidence = _best_reranker_score(initially_ranked)
        logger.info(
            "Hybrid retrieval complete qdrant=%s neo4j_seeds=%s merged=%s best_reranker_score=%s",
            len(qdrant_chunks), len(graph_chunks), len(initial_candidates),
            f"{confidence:.3f}" if confidence is not None else "unavailable",
        )

        ranked_candidates = initially_ranked
        if settings.neo4j_enabled:
            from app.services.graph_rag_service import retrieve_graph_chunks
            for round_number in range(2, settings.neo4j_retrieval_max_rounds + 1):
                if confidence is not None and confidence >= settings.neo4j_expansion_score_threshold:
                    break

                try:
                    expanded_graph_chunks = await retrieve_graph_chunks(
                        search_query,
                        top_k=max(settings.neo4j_candidate_k * round_number, 25),
                        school_code=school_code,
                        course_code=course_code,
                        query_vector=query_vector,
                        expand_relationships=True,
                        graph_hops=min(round_number, settings.neo4j_graph_hops),
                    )
                except Exception:
                    logger.exception(
                        "Neo4j relationship expansion failed round=%s; keeping current candidates",
                        round_number,
                    )
                    break

                expanded_candidates = _merge_candidates(initial_candidates, expanded_graph_chunks)
                if len(expanded_candidates) == len(initial_candidates):
                    logger.info("Neo4j expansion stopped round=%s reason=no_new_candidates", round_number)
                    break

                initial_candidates = expanded_candidates
                ranked_candidates = await rerank_chunks(
                    search_query, initial_candidates, top_k=10,
                )
                confidence = _best_reranker_score(ranked_candidates)
                logger.info(
                    "Hybrid retrieval expansion round=%s/%s graph_candidates=%s merged=%s best_reranker_score=%s threshold=%.3f",
                    round_number, settings.neo4j_retrieval_max_rounds,
                    len(expanded_graph_chunks), len(initial_candidates),
                    f"{confidence:.3f}" if confidence is not None else "unavailable",
                    settings.neo4j_expansion_score_threshold,
                )

        reranked = ranked_candidates[:5]
        return json.dumps({"chunks": reranked}, ensure_ascii=False, default=str)
    except Exception as error:
        logger.exception("RAG retrieval tool failed")
        return json.dumps({"chunks": [], "error": str(error)}, ensure_ascii=False)


def parse_tool_result(result: Any) -> tuple[list[dict[str, Any]], str | None]:
    """Normalize the structured JSON result returned by the LangChain tool."""
    if not isinstance(result, str):
        return [], "RAG retrieval tool returned an invalid result"
    try:
        payload = json.loads(result)
    except json.JSONDecodeError:
        return [], "RAG retrieval tool returned invalid JSON"
    if not isinstance(payload, dict):
        return [], "RAG retrieval tool returned an invalid payload"
    chunks = payload.get("chunks")
    error = payload.get("error")
    normalized_chunks = [chunk for chunk in chunks if isinstance(chunk, dict)] if isinstance(chunks, list) else []
    return normalized_chunks, error if isinstance(error, str) else None
