from pydantic import BaseModel


class RetrievedChunk(BaseModel):
    chunk_id: str
    score: float
    text: str
    table_html: str | None = None

    document_id: str | None = None
    file_name: str | None = None
    page_number: int | None = None
    metadata: dict = {}