from pydantic import BaseModel, ConfigDict, Field

class TicketCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    query: str = Field(..., min_length=1, max_length=10000)
    session_id: str | None = Field(default=None, max_length=128)
    reason: str | None = Field(default="No answer found from RAG", max_length=500)
