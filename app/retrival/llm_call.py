"""
Utility module to query the vector store and generate an answer with the LLM.

Notes:
- No side effects on import (no infinite loops, no environment loading in multiple places).
- Uses shared cached resources to avoid redundant initialization.
"""

from __future__ import annotations

import json
import os
from typing import Any, Iterable

from langchain_core.messages import HumanMessage
from langchain_openai import ChatOpenAI

from app.core.bootstrap import bootstrap
from app.core.resources import get_vector_store


bootstrap()


def _get_llm() -> ChatOpenAI:
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise ValueError("OPENAI_API_KEY must be set in the environment.")
    model = os.getenv("ANSWER_MODEL", "gpt-5.2")
    return ChatOpenAI(model=model, temperature=0, api_key=api_key)


def _iter_chunks(query: str) -> Iterable[Any]:
    top_k = max(1, int(os.getenv("ANSWER_TOP_K", "5")))
    return get_vector_store().similarity_search(query, k=top_k)


def generate_final_answer(query: str) -> str:
    """Generate an answer from vector-retrieved chunks (optionally includes images)."""

    chunks = list(_iter_chunks(query))
    if not chunks:
        return "I don't have enough information to answer that question based on the provided documents."

    llm = _get_llm()

    prompt_text = f"""Based on the following documents, please answer this question: {query}

CONTENT TO ANALYZE:
"""

    for i, chunk in enumerate(chunks, start=1):
        prompt_text += f"--- Document {i} ---\n"
        metadata = getattr(chunk, "metadata", None) or {}
        original_content = metadata.get("original_content")
        if isinstance(original_content, str):
            try:
                original_data = json.loads(original_content)
            except Exception:
                original_data = {}
        elif isinstance(original_content, dict):
            original_data = original_content
        else:
            original_data = {}

        raw_text = original_data.get("raw_text", "")
        if isinstance(raw_text, str) and raw_text.strip():
            prompt_text += f"TEXT:\n{raw_text}\n\n"

        tables_html = original_data.get("tables_html", [])
        if isinstance(tables_html, list) and tables_html:
            prompt_text += "TABLES:\n"
            for j, table in enumerate(tables_html[:5], start=1):
                if isinstance(table, str) and table.strip():
                    prompt_text += f"Table {j}:\n{table}\n\n"

        prompt_text += "\n"

    prompt_text += """
Please provide a clear, short answer using the text. If the documents don't contain sufficient information to answer the question, say:
"I don't have enough information to answer that question based on the provided documents."

ANSWER:"""

    message_content: list[dict[str, Any]] = [{"type": "text", "text": prompt_text}]

    # Add images (best-effort); vision-capable models will use them.
    for chunk in chunks:
        metadata = getattr(chunk, "metadata", None) or {}
        original_content = metadata.get("original_content")
        if not original_content:
            continue
        try:
            original_data = json.loads(original_content) if isinstance(original_content, str) else original_content
        except Exception:
            continue

        images_base64 = original_data.get("images_base64", [])
        if not isinstance(images_base64, list):
            continue

        for image_base64 in images_base64[:10]:
            if isinstance(image_base64, str) and image_base64.strip():
                message_content.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{image_base64}"},
                    }
                )

    message = HumanMessage(content=message_content)
    response = llm.invoke([message])
    return getattr(response, "content", "") or ""


if __name__ == "__main__":
    while True:
        inp = input("> ").strip()
        if not inp:
            continue
        print(generate_final_answer(inp))

