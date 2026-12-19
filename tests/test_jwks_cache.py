import asyncio
import json

from app.services import auth_service


def test_jwks_survives_new_process_cache_using_redis(monkeypatch):
    stored = {}
    calls = {"http": 0}
    jwks = {"keys": [{"kid": "test-key", "kty": "RSA"}]}

    class FakeRedis:
        async def get(self, key):
            return stored.get(key)

        async def setex(self, key, _ttl, value):
            stored[key] = value

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return jwks

    class FakeHttpClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def get(self, _url):
            calls["http"] += 1
            return FakeResponse()

    redis = FakeRedis()
    monkeypatch.setattr(auth_service, "_get_supabase_base_url", lambda: "https://example.supabase.co")
    monkeypatch.setattr(auth_service.httpx, "AsyncClient", FakeHttpClient)
    first = auth_service.JWKSCache()
    second = auth_service.JWKSCache()
    monkeypatch.setattr(first, "_redis_client", lambda: redis)
    monkeypatch.setattr(second, "_redis_client", lambda: redis)

    async def check():
        assert await first.get_jwks() == jwks
        assert await second.get_jwks() == jwks

    asyncio.run(check())
    assert calls["http"] == 1
    assert json.loads(next(iter(stored.values()))) == jwks
