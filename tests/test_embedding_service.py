"""Embedding calls use the same model default as startup checks and ingestion."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.core.config import settings
from app.services.embedding_service import embed_query


class EmbeddingServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_query_uses_default_model_when_unconfigured(self):
        create = AsyncMock(return_value=SimpleNamespace(
            data=[SimpleNamespace(embedding=[0.1, 0.2])],
            model="text-embedding-3-large",
            usage=None,
        ))
        client = SimpleNamespace(embeddings=SimpleNamespace(create=create))
        with patch.object(settings, "embedding_model", None), \
             patch("app.services.embedding_service.get_openai_client", return_value=client):
            result = await embed_query("hello")
        self.assertEqual(result, [0.1, 0.2])
        create.assert_awaited_once_with(model="text-embedding-3-large", input="hello")
