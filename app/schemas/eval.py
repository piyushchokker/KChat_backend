from typing import Annotated, Any

from pydantic import BaseModel, Field


class EvalSample(BaseModel):
    question: str = Field(..., min_length=1, max_length=4000)
    answer: str = Field(..., min_length=1, max_length=20000)
    contexts: list[Annotated[str, Field(max_length=20000)]] = Field(default_factory=list, max_length=50)
    ground_truth: str | None = Field(default=None, max_length=20000)


class EvalRequest(BaseModel):
    samples: list[EvalSample] = Field(..., min_length=1, max_length=50)
    metrics: list[Annotated[str, Field(max_length=100)]] | None = Field(default=None, max_length=20)


class EvalResponse(BaseModel):
    status: str
    total_samples: int
    scores: dict[str, Any] | None = None
    per_sample_scores: list[dict[str, Any]] = Field(default_factory=list)


class LiveEvalRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=4000)
    metrics: list[Annotated[str, Field(max_length=100)]] | None = Field(default=None, max_length=20)
    top_k: int = Field(default=5, ge=1, le=20)


class LiveEvalResponse(BaseModel):
    status: str
    question: str
    answer: str
    contexts: list[str] = Field(default_factory=list)
    scores: dict[str, Any] | None = None
    per_sample_scores: list[dict[str, Any]] = Field(default_factory=list)
