import asyncio

from app.services import generation_service


def test_first_token_is_yielded_before_provider_finishes(monkeypatch):
    async def check():
        release = asyncio.Event()

        async def provider(_user_message, _system_message, _usage_stats):
            yield "first "
            await release.wait()
            yield "second"

        monkeypatch.setattr(generation_service, "_stream_openai", provider)
        stream = generation_service.stream_text("question")
        first = await asyncio.wait_for(anext(stream), timeout=1)
        assert first == "first "
        release.set()
        assert await asyncio.wait_for(anext(stream), timeout=1) == "second"
        try:
            await anext(stream)
        except StopAsyncIteration:
            pass
        else:
            raise AssertionError("Stream returned extra content")

    asyncio.run(check())
