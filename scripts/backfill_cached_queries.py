"""Idempotently embed public cached_quries FAQ rows into the configured cache.

Run from the backend directory:
    uv run python scripts/backfill_cached_queries.py --dry-run
    uv run python scripts/backfill_cached_queries.py
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from qdrant_client.http import models

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.cache.semantic_cache import SemanticCache
from app.core.config import settings
from app.documents.repository import SupabaseDocumentRepository, close_repository_clients
from app.services.embedding_service import get_openai_client
from app.services.qdrant_service import get_qdrant_client

logger = logging.getLogger("cached_quries_backfill")
TABLE = "cached_quries"
PAGE_SIZE = 500


def args_parser() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Check configuration and row counts without writing")
    parser.add_argument("--batch-size", type=int, default=64, help="Embedding and Qdrant upsert batch size")
    parser.add_argument("--limit", type=int, default=None, help="Process at most this many rows")
    return parser.parse_args()


async def fetch_rows(repository: SupabaseDocumentRepository, limit: int | None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    offset = 0
    while limit is None or len(rows) < limit:
        page_limit = min(PAGE_SIZE, limit - len(rows)) if limit is not None else PAGE_SIZE
        page, _ = await repository.request("GET", TABLE, params={
            "select": "id,query,answer,is_vectorized",
            "order": "created_at.asc",
            "limit": str(page_limit),
            "offset": str(offset),
        })
        if not page:
            break
        rows.extend(page)
        offset += len(page)
        if len(page) < page_limit:
            break
    return rows


async def mark_vectorized(repository: SupabaseDocumentRepository, row_id: str, normalized: str) -> None:
    await repository.request("PATCH", TABLE, params={"id": f"eq.{row_id}"}, payload={
        "normalized_query": normalized,
        "is_vectorized": True,
        "vectorized_at": datetime.now(timezone.utc).isoformat(),
    }, prefer="return=minimal")


async def run(*, dry_run: bool, batch_size: int, limit: int | None) -> dict[str, int]:
    if batch_size < 1 or batch_size > 256:
        raise ValueError("--batch-size must be between 1 and 256")
    if not settings.semantic_cache_enabled:
        raise RuntimeError("SEMANTIC_CACHE_ENABLED is false")
    embedding_model = settings.embedding_model or "text-embedding-3-large"
    if not settings.openai_api_key:
        raise RuntimeError("OPENAI_API_KEY must be configured")
    if not settings.qdrant_url or not settings.qdrant_cache_collection_name:
        raise RuntimeError("QDRANT_URL and QDRANT_CACHE_COLLECTION_NAME must be configured")

    repository = SupabaseDocumentRepository()
    cache = SemanticCache()
    try:
        rows = await fetch_rows(repository, limit)
        eligible = [row for row in rows if str(row.get("query") or "").strip()
                    and str(row.get("answer") or "").strip()]
        skipped = len(rows) - len(eligible)
        print(f"Rows fetched: {len(rows)} | eligible: {len(eligible)} | skipped empty: {skipped}")
        print(f"Qdrant collection: {cache.collection_name} | embedding model: {embedding_model} | dimensions: {settings.embedding_vector_size}")
        if dry_run:
            return {"fetched": len(rows), "eligible": len(eligible), "skipped": skipped, "upserted": 0}

        await cache.ensure_collection()
        client = get_qdrant_client()
        openai = get_openai_client()
        done = 0
        for start in range(0, len(eligible), batch_size):
            batch = eligible[start:start + batch_size]
            normalized_queries = [cache._normalize_query(str(row["query"])) for row in batch]
            response = await openai.embeddings.create(
                model=embedding_model,
                input=normalized_queries,
            )
            vectors = [item.embedding for item in sorted(response.data, key=lambda item: item.index)]
            if len(vectors) != len(batch):
                raise RuntimeError(f"Embedding count mismatch: expected {len(batch)}, got {len(vectors)}")

            points: list[models.PointStruct] = []
            for row, normalized, vector in zip(batch, normalized_queries, vectors, strict=True):
                row_id = str(row["id"])
                points.append(models.PointStruct(
                    id=row_id,
                    vector=vector,
                    payload={
                        "query": normalized,
                        "normalized_query": normalized,
                        "answer": str(row["answer"]).strip(),
                        "user_id": "",
                        "session_id": None,
                        "sources": [],
                        "created_at": int(datetime.now(timezone.utc).timestamp()),
                        "expires_at": None,
                        "cache_scope": "global",
                        "cached_query_id": row_id,
                        "source": "supabase.cached_quries",
                    },
                ))
            await client.upsert(collection_name=cache.collection_name, points=points, wait=True)

            # The vector write completes before marking source rows. If the
            # process stops here, rerunning is safe because point IDs are stable.
            await asyncio.gather(*(
                mark_vectorized(repository, str(row["id"]), normalized)
                for row, normalized in zip(batch, normalized_queries, strict=True)
            ))
            done += len(batch)
            print(f"Backfilled {done}/{len(eligible)}")

        return {"fetched": len(rows), "eligible": len(eligible), "skipped": skipped, "upserted": done}
    finally:
        await close_repository_clients()


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    options = args_parser()
    result = await run(dry_run=options.dry_run, batch_size=options.batch_size, limit=options.limit)
    print("Result:", result)


if __name__ == "__main__":
    asyncio.run(main())
