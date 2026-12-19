"""Verify cached_quries source flags and Qdrant availability without printing FAQ text."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from qdrant_client.http import models

from app.cache.semantic_cache import SemanticCache
from app.documents.repository import SupabaseDocumentRepository, close_repository_clients
from app.services.embedding_service import embed_query
from app.services.qdrant_service import get_qdrant_client


async def main() -> None:
    cache = SemanticCache()
    repository = SupabaseDocumentRepository()
    try:
        rows, _ = await repository.request("GET", "cached_quries", params={
            "select": "id,query,answer,is_vectorized",
            "order": "created_at.asc", "limit": "1",
        })
        if not rows:
            raise RuntimeError("Supabase cached_quries contains no rows")
        row = rows[0]
        await cache.ensure_collection()
        qdrant = get_qdrant_client()
        filter_ = models.Filter(must=[
            models.FieldCondition(key="cache_scope", match=models.MatchValue(value="global")),
            models.FieldCondition(key="source", match=models.MatchValue(value="supabase.cached_quries")),
        ])
        count = await qdrant.count(collection_name=cache.collection_name, count_filter=filter_, exact=True)
        vector = await embed_query(cache._normalize_query(row["query"]))
        sample = await qdrant.query_points(
            collection_name=cache.collection_name,
            query=vector,
            query_filter=models.Filter(must=[
                models.FieldCondition(key="cache_scope", match=models.MatchValue(value="global")),
                models.FieldCondition(key="cached_query_id", match=models.MatchValue(value=str(row["id"]))),
            ]),
            limit=1, with_payload=True, with_vectors=False,
        )
        hit = bool(sample.points and sample.points[0].payload and sample.points[0].payload.get("answer"))
        id_match = bool(sample.points and str(sample.points[0].id) == str(row["id"]))
        app_lookup = await cache.lookup(
            row["query"], user_id="backfill-verification", filters={"prompt_revision": "verification"}
        )
        app_lookup_hit = bool(app_lookup and app_lookup.get("answer")
                              and (app_lookup.get("metadata") or {}).get("cache_scope") == "global")
        print(f"Qdrant global cached_quries points: {count.count}")
        print(f"Sample exact cached FAQ is searchable and has an answer: {hit}")
        print(f"Stable Supabase UUID matches Qdrant point ID: {id_match}")
        print(f"Application SemanticCache lookup can return a global FAQ: {app_lookup_hit}")
        if count.count != 691 or not hit or not id_match or not row.get("is_vectorized") or not app_lookup_hit:
            raise SystemExit("Verification failed")
        print("Verification passed")
    finally:
        await close_repository_clients()


if __name__ == "__main__":
    asyncio.run(main())
