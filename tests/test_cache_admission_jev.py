import asyncio
from types import SimpleNamespace

from app.agents import cache_admission


def test_jev_admission_uses_editable_prompt_and_confidence(monkeypatch):
    seen = {}

    async def prompt(_agent_id):
        return "Review {{query}} against {{answer}} and choose admit or reject."

    class FakeClient:
        def __init__(self, **options):
            seen["options"] = options

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def system_one(self, *, state, questions):
            seen["state"] = state
            seen["instructions"] = questions["cache_decision"].instructions
            return SimpleNamespace(choices={"cache_decision": SimpleNamespace(
                choice="admit", probabilities={"admit": 0.91, "reject": 0.09},
            )}, usage=None)

    monkeypatch.setattr(cache_admission, "get_agent_prompt", prompt)
    monkeypatch.setattr(cache_admission, "get_settings", lambda: SimpleNamespace(
        jev_provider="openrouter", openrouter_api_key="test-key", typesafe_api_key=None,
        jev_model=None, openrouter_base_url="https://openrouter.ai/api",
        jev_confidence_threshold=0.75,
    ))
    monkeypatch.setattr("typesafe_sdk.AsyncTypeSafeClient", FakeClient)
    result = asyncio.run(cache_admission._judge({
        "query": "What is photosynthesis?", "answer": "Plants convert light into chemical energy.",
    }))

    assert result["admitted"] is True
    assert "What is photosynthesis?" in seen["instructions"]
    assert seen["state"]["answer"] == "Plants convert light into chemical energy."
