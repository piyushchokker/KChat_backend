from typing import Any

from pydantic import BaseModel, Field


class CacheCheckResult(BaseModel):
    cache_hit: bool = False
    answer: str | None = None
    score: float | None = None
    cached_query: str | None = None
    sources: list[dict[str, Any]] = Field(default_factory=list)
    metadata: dict[str, Any] | None = None
