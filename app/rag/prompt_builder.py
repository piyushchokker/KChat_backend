"""Prompt building placeholder."""

from typing import List


def build_prompt(query: str, contexts: List[str]) -> str:
    """Construct a simple prompt from query and contexts."""
    context_block = "\n".join(contexts)
    return f"Query: {query}\n\nContext:\n{context_block}\n"
