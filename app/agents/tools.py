"""Tools available to the query routing agent."""

import json
import logging
from typing import Any

from langchain_core.tools import tool

from app.services.reranker_service import rerank_chunks
from app.services.retrieval_service import retrieve_top_chunks
from app.core.config import settings

logger = logging.getLogger(__name__)


@tool("search_university_documents", description="Search university documents for verified information relevant to a query.")
async def rag_retrieval(search_query: str, school_code: str | None = None,
                        course_code: str | None = None) -> str:
    """Retrieve and rerank university document chunks for a search query."""
    try:
        candidates = []
        if settings.neo4j_enabled:
            try:
                from app.services.graph_rag_service import retrieve_graph_chunks

                candidates = await retrieve_graph_chunks(search_query, top_k=settings.neo4j_candidate_k,
                                                         school_code=school_code, course_code=course_code)
            except Exception:
                logger.exception("Neo4j GraphRAG lookup failed; falling back to Qdrant retrieval")
        if not candidates:
            candidates = await retrieve_top_chunks(search_query, top_k=25,
                                                   school_code=school_code, course_code=course_code)
        reranked = await rerank_chunks(search_query, candidates, top_k=5)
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
