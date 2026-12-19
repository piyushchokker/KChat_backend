"""Build Neo4j GraphRAG nodes for already-indexed Qdrant university chunks.

Run from the backend directory after setting NEO4J_* and QDRANT_* variables:
    python scripts/backfill_neo4j_graph.py
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from qdrant_client.http import models

from app.core.config import settings
from app.documents.repository import SupabaseDocumentRepository, close_repository_clients
from app.services.graph_rag_service import (
    close_graph_store,
    index_document_graph,
    initialize_graph_store,
)
from app.services.qdrant_service import get_qdrant_client

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("graph-backfill")


def _point_vector(vector: Any) -> list[float] | None:
    if isinstance(vector, list):
        return [float(value) for value in vector]
    if isinstance(vector, dict):
        dense = vector.get(settings.qdrant_dense_vector_name)
        if dense is None and vector:
            dense = next(iter(vector.values()))
        if isinstance(dense, list):
            return [float(value) for value in dense]
    return None


async def _indexed_points(document_id: str) -> list[Any]:
    qdrant = get_qdrant_client()
    selector = models.Filter(must=[
        models.FieldCondition(
            key="metadata.document_id",
            match=models.MatchValue(value=document_id),
        )
    ])
    points: list[Any] = []
    offset = None
    while True:
        batch, offset = await qdrant.scroll(
            collection_name=settings.qdrant_collection_name,
            scroll_filter=selector,
            limit=128,
            offset=offset,
            with_payload=True,
            with_vectors=True,
        )
        points.extend(batch)
        if offset is None:
            return points


async def backfill() -> None:
    if not settings.neo4j_enabled:
        raise RuntimeError("Set NEO4J_ENABLED=true before running the GraphRAG backfill")
    if not settings.qdrant_collection_name:
        raise RuntimeError("QDRANT_COLLECTION_NAME is required for the GraphRAG backfill")

    await initialize_graph_store()
    repository = SupabaseDocumentRepository()
    qdrant = get_qdrant_client()
    offset = 0
    page_size = 100
    total = 0
    try:
        while True:
            rows, _ = await repository.request(
                "GET",
                "documents",
                params={
                    "select": "id,title,file_name,storage_path,type_code,school_code,course_code",
                    "order": "created_at.asc",
                    "limit": str(page_size),
                    "offset": str(offset),
                },
            )
            if not isinstance(rows, list) or not rows:
                break
            for document in rows:
                if not isinstance(document, dict) or not document.get("id"):
                    continue
                document_id = str(document["id"])
                points = await _indexed_points(document_id)
                indexed: list[tuple[dict[str, Any], str, list[float]]] = []
                for point in points:
                    payload = point.payload or {}
                    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
                    text = payload.get("page_content") or payload.get("text") or metadata.get("raw_text")
                    vector = _point_vector(point.vector)
                    if isinstance(text, str) and text.strip() and vector:
                        indexed.append((metadata, text.strip(), vector))
                indexed.sort(key=lambda item: int(item[0].get("chunk_index") or 0))
                if not indexed:
                    logger.info("Skip document_id=%s: no embedded Qdrant chunks", document_id)
                    continue
                await index_document_graph(
                    document_id=document_id,
                    filename=str(document.get("file_name") or document.get("title") or "document"),
                    chunks=[(text, meta.get("page_number")) for meta, text, _ in indexed],
                    embeddings=[vector for _, _, vector in indexed],
                    metadata={**document, "storage_path": document.get("storage_path")},
                )
                total += 1
                logger.info("Backfilled document_id=%s chunks=%s total=%s",
                            document_id, len(indexed), total)
            offset += len(rows)
            if len(rows) < page_size:
                break
    finally:
        await close_graph_store()
        await close_repository_clients()
        await qdrant.close()
    logger.info("Neo4j GraphRAG backfill complete documents=%s", total)


if __name__ == "__main__":
    asyncio.run(backfill())
