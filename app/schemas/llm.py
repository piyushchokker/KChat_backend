from typing import Literal

from pydantic import BaseModel, Field


ChatRole = Literal["system", "user", "assistant"]


class ChatMessage(BaseModel):
    role: ChatRole
    content: str = Field(..., min_length=1)


class LLMChatRequest(BaseModel):
    messages: list[ChatMessage] = Field(..., min_length=1)
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_tokens: int | None = Field(default=None, ge=1, le=2192)


class ChatResponse(BaseModel):
    answer: str
    model: str


class StreamChunk(BaseModel):
    delta: str


class StreamDone(BaseModel):
    status: Literal["completed"] = "completed"