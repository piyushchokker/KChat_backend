"""Tests for the Supabase adapter without external network or credentials."""

import unittest
import asyncio
from unittest.mock import patch

import httpx
from app.core.config import settings

from app.documents.repository import (
    DocumentActor,
    DocumentRepositoryError,
    SupabaseDocumentRepository,
)


class FakeAsyncClient:
    calls = []
    next_response = None

    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def request(self, method, url, *, params=None, json=None, headers=None):
        self.__class__.calls.append({
            "method": method, "url": url, "params": params,
            "json": json, "headers": headers,
        })
        if self.__class__.next_response is not None:
            return self.__class__.next_response
        request = httpx.Request(method, url)
        return httpx.Response(200, json=[{"id": "u-1", "auth_id": "auth-1", "role": "admin", "is_allowed": True}], request=request)


class DocumentRepositoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FakeAsyncClient.calls = []
        FakeAsyncClient.next_response = None
        self.repository = SupabaseDocumentRepository(
            base_url="https://project.example", service_key="service-key-test-value"
        )

    def test_requires_service_endpoint_and_key(self):
        with patch.object(settings, "database_provider", "supabase"):
            with self.assertRaises(DocumentRepositoryError) as raised:
                SupabaseDocumentRepository(base_url="", service_key="")
        self.assertEqual(raised.exception.status_code, 503)

    async def test_actor_lookup_uses_auth_id_and_returns_role_model(self):
        with patch("app.documents.repository.httpx.AsyncClient", FakeAsyncClient):
            actor = await self.repository.current_actor("auth-1")
        self.assertEqual(actor, DocumentActor(auth_id="auth-1", id="u-1", role="admin", is_allowed=True))
        call = FakeAsyncClient.calls[0]
        self.assertEqual(call["method"], "GET")
        self.assertTrue(call["url"].endswith("/rest/v1/users"))
        self.assertEqual(call["params"]["auth_id"], "eq.auth-1")
        self.assertIn("Authorization", call["headers"])

    async def test_postgrest_error_is_mapped_without_leaking_request_credentials(self):
        request = httpx.Request("GET", "https://project.example/rest/v1/users")
        FakeAsyncClient.next_response = httpx.Response(
            400, json={"code": "PGRST102", "message": "bad payload"}, request=request
        )
        with patch("app.documents.repository.httpx.AsyncClient", FakeAsyncClient):
            with self.assertRaises(DocumentRepositoryError) as raised:
                await self.repository.request("GET", "users")
        self.assertEqual(raised.exception.status_code, 400)
        self.assertEqual(str(raised.exception), "bad payload")
        self.assertNotIn("service-key-test-value", str(raised.exception))

    async def test_empty_actor_lookup_returns_not_found(self):
        request = httpx.Request("GET", "https://project.example/rest/v1/users")
        FakeAsyncClient.next_response = httpx.Response(200, json=[], request=request)
        with patch("app.documents.repository.httpx.AsyncClient", FakeAsyncClient):
            with self.assertRaises(DocumentRepositoryError) as raised:
                await self.repository.current_actor("missing-auth-id")
        self.assertEqual(raised.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()


def test_default_repository_reuses_async_http_client(monkeypatch):
    from app.documents import repository as module

    created = []

    class PooledClient:
        is_closed = False

        def __init__(self, **_kwargs):
            created.append(self)

        async def request(self, method, url, **_kwargs):
            return httpx.Response(200, json=[], request=httpx.Request(method, url))

        async def aclose(self):
            self.is_closed = True

    monkeypatch.setattr(module.httpx, "AsyncClient", PooledClient)
    monkeypatch.setattr(module.settings, "database_provider", "supabase")
    monkeypatch.setattr(module.settings, "supabase_url", "https://project.example")
    monkeypatch.setattr(module.settings, "supabase_key", "test-key")

    async def check():
        await module.SupabaseDocumentRepository().request("GET", "users")
        await module.SupabaseDocumentRepository().request("GET", "users")
        await module.close_repository_clients()

    asyncio.run(check())
    assert len(created) == 1
    assert created[0].is_closed
