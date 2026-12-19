from pydantic import BaseModel, Field


class CreateSessionRequest(BaseModel):
    title: str | None = Field(default=None, max_length=120)


class CreateSessionResponse(BaseModel):
    session_id: str
    title: str | None = None

class HistoryResponse(BaseModel):
    session_id: str
    messages: list[dict]
