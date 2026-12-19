"""RAG pipeline placeholder."""

from app.rag.prompt_builder import build_prompt
from app.rag.retriever import Retriever
from app.rag.vector_store import VectorStore


def run_pipeline(query: str) -> str:
    """Run a placeholder RAG pipeline and return a prompt."""
    store = VectorStore()
    store.initialize()
    retriever = Retriever(store)
    contexts = retriever.retrieve(query)
    return build_prompt(query, contexts)
