from functools import lru_cache

from openai import AsyncOpenAI

from app.core.config import get_settings

@lru_cache
def get_openai_client() -> AsyncOpenAI:
    settings = get_settings()

    if not settings.openai_api_key:
        raise ValueError("OPENAI_API_KEY is not set in environment variables")

    return AsyncOpenAI(
        api_key=settings.openai_api_key,
        timeout=settings.llm_timeout,
        max_retries=settings.llm_max_retries,
    )

