from functools import lru_cache

from openai import AsyncOpenAI

from app.core.config import settings
from app.observability import current_context
from app.observability.pricing import RATE_CARD_VERSION, estimate_token_cost
import time


@lru_cache
def get_openai_client() -> AsyncOpenAI:
    if not settings.openai_api_key:
        raise RuntimeError("OPENAI_API_KEY is missing")

    return AsyncOpenAI(
        api_key=settings.openai_api_key,
    )


async def embed_query(query: str) -> list[float]:
    client = get_openai_client()
    model_name = settings.embedding_model or "text-embedding-3-large"
    started = time.perf_counter()
    try:
        response = await client.embeddings.create(
            model=model_name,
            input=query,
        )
    except Exception as error:
        recorder = current_context()
        if recorder:
            recorder.record("embedding.query", started=started, status="error",
                            provider="openai", model=model_name,
                            cost_status="unknown", failure_type=type(error).__name__)
        raise

    recorder = current_context()
    if recorder:
        usage = getattr(response, "usage", None)
        tokens = getattr(usage, "prompt_tokens", None)
        model = getattr(response, "model", None) or model_name
        estimated_tokens = int(tokens) if tokens is not None else max(1, (len(query) + 3) // 4)
        cost = estimate_token_cost("openai", model, estimated_tokens, 0)
        recorder.record("embedding.query", started=started, provider="openai", model=model,
                        input_tokens=estimated_tokens, output_tokens=0, cost_usd=cost,
                        cost_status="estimated" if cost is not None else "unknown",
                        rate_card_version=RATE_CARD_VERSION,
                        token_estimation="provider_usage" if tokens is not None else "characters_divided_by_4")

    return response.data[0].embedding
