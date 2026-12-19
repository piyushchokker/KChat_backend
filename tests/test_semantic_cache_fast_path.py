import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.cache import semantic_cache as module


def test_repeated_exact_hit_skips_embedding_and_qdrant(monkeypatch):
    monkeypatch.setattr(module.settings, "semantic_cache_enabled", True)
    client = SimpleNamespace(
        collection_exists=AsyncMock(return_value=True),
        create_payload_index=AsyncMock(),
        query_points=AsyncMock(return_value=SimpleNamespace(points=[SimpleNamespace(
            score=0.99, payload={"answer": "Cached answer", "query": "hello", "sources": []}
        )])),
    )
    embed = AsyncMock(return_value=[0.1, 0.2])
    monkeypatch.setattr(module, "get_qdrant_client", lambda: client)
    monkeypatch.setattr(module, "embed_query", embed)
    cache = module.SemanticCache(similarity_threshold=0.9)

    async def run_lookups():
        first = await cache.lookup("Hello", user_id="student-1", filters={"prompt_revision": "v1"})
        second = await cache.lookup("  hello  ", user_id="student-1", filters={"prompt_revision": "v1"})
        await cache.lookup("hello", user_id="student-2", filters={"prompt_revision": "v1"})
        return first, second

    first, second = asyncio.run(run_lookups())

    assert first == second
    assert client.query_points.await_count == 2
    assert client.create_payload_index.await_count == 2

    assert embed.await_count == 2
