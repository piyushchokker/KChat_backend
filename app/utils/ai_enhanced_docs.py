# import json
# from typing import List
# from langchain_core.documents import Document
# from langchain_core.messages import HumanMessage
# from langchain_openai import ChatOpenAI
# from dotenv import load_dotenv
# import os
# import asyncio

# load_dotenv()

# OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
# RAG_ROUTER_MODEL = os.getenv("RAG_ROUTER_MODEL")

# def separate_content_types(chunk):
#     """Analyze what types of content are in a chunk"""
#     content_data = {
#         'text': chunk.text,
#         'tables': [],
#         'images': [],
#         'types': ['text']
#     }
    
#     # Check for tables and images in original elements
#     if hasattr(chunk, 'metadata') and hasattr(chunk.metadata, 'orig_elements'):
#         for element in chunk.metadata.orig_elements:
#             element_type = type(element).__name__
            
#             # Handle tables
#             if element_type == 'Table':
#                 content_data['types'].append('table')
#                 table_html = getattr(element.metadata, 'text_as_html', element.text)
#                 content_data['tables'].append(table_html)
            
#             # Handle images
#             elif element_type == 'Image':
#                 if hasattr(element, 'metadata') and hasattr(element.metadata, 'image_base64'):
#                     content_data['types'].append('image')
#                     content_data['images'].append(element.metadata.image_base64)
    
#     content_data['types'] = list(set(content_data['types']))
#     return content_data


# # -----------------------------
# # Async AI Summary
# # -----------------------------
# async def create_ai_enhanced_summary_async(
#     llm,
#     text: str,
#     tables: List[str],
#     images: List[str],
#     semaphore: asyncio.Semaphore
# ) -> str:

#     async with semaphore:  # rate limit control
#         try:
#             prompt_text = f"""
# You are creating a searchable description for document content retrieval.

# CONTENT TO ANALYZE:
# TEXT CONTENT:
# {text}
# """

#             if tables:
#                 prompt_text += "TABLES:\n"
#                 for i, table in enumerate(tables):
#                     prompt_text += f"Table {i+1}:\n{table}\n\n"

#             prompt_text += """
# You are an expert information extractor for Retrieval-Augmented Generation (RAG) systems.
# Your task is to convert the given document (text, tables, and any extracted image descriptions) into a clean, structured, and search-optimized semantic summary.

# STRICT RULES:
# Do NOT copy spelling mistakes, formatting issues, or raw artifacts from the input.
# Do NOT preserve noise, broken sentences, or OCR errors.
# Normalize language into clear, correct, and professional English.
# Focus on meaning, not wording.
# Do NOT hallucinate facts not present in the input.
# OUTPUT FORMAT (MANDATORY):
# 1. Key Facts & Data Points

# Extract important factual information such as:

# Numbers, statistics, metrics
# Definitions
# Entities (people, places, systems, organizations)
# Table insights (if present)
# Key outcomes or conclusions
# 2. Main Topics & Concepts

# List the core themes and subject areas covered in the document.
# Group related ideas together.

# 3. Potential User Questions This Content Can Answer

# Generate realistic user queries that this document can help answer in a RAG system.
# Focus on natural search-style questions, for example:

# “What is ...?”
# “How does ... work?”
# “What are the features of ...?”
# 4. Visual Content Insights (if applicable)

# If tables, charts, or images are present:

# Summarize what they represent
# Extract patterns, trends, or comparisons
# Describe insights in words (do NOT describe visuals literally unless needed)
# 5. Alternative Search Terms / Keywords

# Provide a list of:

# Synonyms
# Related technical terms
# Abbreviations
# Alternative phrasings users might search for
# FINAL GOAL:

# Produce a clean, retrieval-optimized knowledge representation that improves semantic search accuracy in a vector database system.
# """

#             message_content = [{"type": "text", "text": prompt_text}]

#             for image_base64 in images:
#                 message_content.append({
#                     "type": "image_url",
#                     "image_url": {"url": f"data:image/jpeg;base64,{image_base64}"}
#                 })

#             message = HumanMessage(content=message_content)

#             response = await llm.ainvoke([message])
#             return response.content

#         except Exception as e:
#             print(f"❌ AI summary failed: {e}")
#             summary = f"{text[:300]}..."
#             if tables:
#                 summary += f" [Contains {len(tables)} table(s)]"
#             if images:
#                 summary += f" [Contains {len(images)} image(s)]"
#             return summary


# # -----------------------------
# # Process Single Chunk Async
# # -----------------------------
# async def process_chunk(chunk, llm, semaphore, index, total,file_metadata):

#     print(f"Processing chunk {index+1}/{total}")

#     content_data = separate_content_types(chunk)

#     if content_data['tables'] or content_data['images']:
#         enhanced_content = await create_ai_enhanced_summary_async(
#             llm,
#             content_data['text'],
#             content_data['tables'],
#             content_data['images'],
#             semaphore
#         )
#     else:
#         enhanced_content = content_data['text']

#     return Document(
#         page_content=enhanced_content,
#         metadata={
#             "id":file_metadata['id'],
#             "title":file_metadata['course'],
#             "school":file_metadata['school'],
#             "file_url":file_metadata['file_url'],
#             "keywords":file_metadata['keywords'],
#             "semester":file_metadata['semester'],
#             "file_name":file_metadata['file_name'],
#             "file_size":file_metadata['file_size'],
#             "created_at":file_metadata['created_at'],
#             "updated_at":file_metadata['updated_at'],
#             "uploaded_by":file_metadata['uploaded_by'],
#             "storage_path":file_metadata['storage_path'],
#             "document_type":file_metadata['document_type'],
#             "effective_from":file_metadata['effective_from'],
#             "effective_till":file_metadata['effective_till'],
#             "issuing_authority":file_metadata['issuing_authority'],

#             "raw_text":content_data['text'],
#             "table_html": content_data['tables'],
#             "image_base64": content_data['images']
            
#         }
#     )

# # -----------------------------
# # Main Async Pipeline
# # -----------------------------
# async def summarise_chunks_async(chunks,file_metadata):

#     print("🧠 Processing chunks asynchronously...")

#     llm = ChatOpenAI(
#     model=RAG_ROUTER_MODEL,
#     temperature=0,
#     api_key=OPENAI_API_KEY
# )

#     # Control concurrency (IMPORTANT)
#     semaphore = asyncio.Semaphore(5)  # tune this (3–10 safe range)

#     tasks = [
#         process_chunk(chunk, llm, semaphore, i, len(chunks),file_metadata)
#         for i, chunk in enumerate(chunks)
#     ]

#     results = await asyncio.gather(*tasks)

#     print(f"✅ Processed {len(results)} chunks")
#     return results




import asyncio
import logging
from typing import Any, List, Optional
from langchain_core.documents import Document
from langchain_core.messages import HumanMessage

from app.core.resources import get_rag_llm


logger = logging.getLogger(__name__)


# -----------------------------
# Helpers
# -----------------------------
def _safe_get_metadata_value(metadata: dict[str, Any], key: str, default: Any = None) -> Any:
    value = metadata.get(key, default)
    return default if value is None else value


def _to_clean_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def _join_tables_for_text(tables: List[str], max_chars_per_table: int = 6000) -> str:
    if not tables:
        return ""

    parts: list[str] = []
    for i, table in enumerate(tables, start=1):
        table_text = _to_clean_str(table)
        if not table_text:
            continue
        if len(table_text) > max_chars_per_table:
            table_text = table_text[:max_chars_per_table] + "... [table truncated]"
        parts.append(f"Table {i}:\n{table_text}")

    return "\n\n".join(parts).strip()


def build_retrieval_content(
    raw_text: str,
    tables: List[str],
) -> str:
    """
    Builds the final page_content used for vector embedding.

    Important design:
    - raw text is preserved for exact-match recall
    - table HTML/text is preserved for row/column recall
    - AI summary is appended as a recall booster, not used as a replacement
    """
    parts: list[str] = []

    raw_text = _to_clean_str(raw_text)
    table_text = _join_tables_for_text(tables)

    if raw_text:
        parts.append(f"RAW TEXT:\n{raw_text}")

    if table_text:
        parts.append(f"TABLE CONTENT:\n{table_text}")


    return "\n\n".join(parts).strip()


# -----------------------------
# Content Separation
# -----------------------------
def separate_content_types(chunk):
    """Analyze what types of content are in a chunk."""
    chunk_text = _to_clean_str(getattr(chunk, "text", ""))

    content_data = {
        "orig_elements":[],
        "text": chunk_text,
        "tables": [],
        "images": [],
        "types": ["text"] if chunk_text else [],
    }

    if hasattr(chunk, "metadata") and hasattr(chunk.metadata, "orig_elements"):
        for element in chunk.metadata.orig_elements:
            element_type = type(element).__name__
            content_data["orig_elements"].append(element)

            # Handle tables from Unstructured
            if element_type == "Table":
                if "table" not in content_data["types"]:
                    content_data["types"].append("table")

                table_value =  getattr(element, "text", "") 
                table_value = _to_clean_str(table_value)

                if table_value:
                    content_data["tables"].append(table_value)

            # Handle images from Unstructured
            # elif element_type == "Image":
            #     image_base64 = getattr(getattr(element, "metadata", None), "image_base64", None)
            #     image_base64 = _to_clean_str(image_base64)

            #     if image_base64:
            #         if "image" not in content_data["types"]:
            #             content_data["types"].append("image")
            #         content_data["images"].append(image_base64)

    content_data["types"] = list(dict.fromkeys(content_data["types"]))
    return content_data


# # -----------------------------
# # Async AI Summary
# # -----------------------------
# async def create_ai_enhanced_summary_async(
#     llm,
#     text: str,
#     tables: List[str],
#     images: List[str],
#     semaphore: asyncio.Semaphore,
# ) -> str:
#     async with semaphore:  # rate limit control
#         try:
#             text = _to_clean_str(text)
#             tables = tables or []
#             images = images or []

#             table_text = _join_tables_for_text(tables)

#             prompt_text = f"""
# You are creating a retrieval-optimized knowledge representation for a Retrieval-Augmented Generation (RAG) system.

# This is NOT a short summary task.
# Your goal is maximum recall during semantic search, keyword search, hybrid search, and reranking.

# CONTENT TO ANALYZE

# TEXT CONTENT:
# {text if text else "No text content present."}

# TABLE CONTENT:
# {table_text if table_text else "No table content present."}

# IMAGE CONTENT:
# {"There are " + str(len(images)) + " attached image(s). Analyze them as part of the same document chunk. Extract visible text, labels, numbers, forms, tables, charts, diagrams, entities, and important visual information." if images else "No image content present."}

# STRICT RULES

# 1. Do not hallucinate or add outside knowledge.
# 2. Do not over-compress. Preserve all retrievable facts.
# 3. Preserve exact names, headings, section titles, acronyms, abbreviations, clause names, policy names, form names, table labels, document names, numbers, dates, limits, percentages, amounts, conditions, exceptions, and eligibility rules.
# 4. Correct obvious OCR/spelling errors only when the intended meaning is clear.
# 5. If OCR text is unclear, mention the uncertainty instead of guessing.
# 6. If a table is present, convert it into readable row-wise text. Preserve every meaningful row and column label.
# 7. If an image is present, extract useful visible information. Do not merely say "image present". do not make any summery for K. R. Mangalam University logo completely igonre it. Focus on text, numbers, tables, charts, diagrams, forms, labels, and other useful information in the image.
# 8. If a value, table cell, included status, comment, date, amount, or field is blank, write "Not specified".
# 9. Include synonyms and alternate search terms only when they are directly supported by the content.
# 10. Keep rare terms and domain-specific wording because users may search exact terms.
# 11. Do not output markdown tables.
# 12. Do not explain your process.
# 13. Output only the structured retrieval summary.

# OUTPUT FORMAT

# Chunk Title:
# [Short descriptive title]

# Section Context:
# [What this chunk is about and where it likely belongs]

# Main Searchable Content:
# [Detailed retrieval-friendly representation of the source content. Preserve important facts, requirements, definitions, entities, numbers, dates, conditions, and exact terms.]

# Tables Converted To Text:
# [Convert every table into row-wise text. If no table exists, write "No table present."]

# Images Converted To Text:
# [Extract and describe useful information from images. If no image exists, write "No image present."]

# Important Facts And Data Points:
# [List key facts, numbers, names, definitions, requirements, conclusions, conditions, exceptions, or limits.]

# Important Entities And Terms:
# [List important people, organizations, systems, policies, documents, forms, acronyms, technical terms, dates, and identifiers.]

# Potential User Questions:
# [List 5 to 10 realistic questions this chunk can answer.]

# Alternative Search Terms And Keywords:
# [List useful synonyms, abbreviations, alternate phrasings, and keyword variants that are supported by the content.]

# Limitations Or Unclear Parts:
# [Mention unclear OCR, missing values, broken text, blank fields, or uncertainty. If none, write "No major limitations."]
# """.strip()

#             message_content: list[dict[str, Any]] = [{"type": "text", "text": prompt_text}]

#             # for image_base64 in images:
#             #     # Assumes JPEG base64 from Unstructured. If your extractor emits PNG/WebP,
#             #     # store mime type separately and change this prefix accordingly.
#             #     message_content.append(
#             #         {
#             #             "type": "image_url",
#             #             "image_url": {"url": f"data:image/jpeg;base64,{image_base64}"},
#             #         }
#             #     )

#             message = HumanMessage(content=message_content)
#             response = await llm.ainvoke([message])

#             content = getattr(response, "content", "")
#             if isinstance(content, list):
#                 content = "\n".join(
#                     part.get("text", "") if isinstance(part, dict) else str(part)
#                     for part in content
#                 )

#             content = _to_clean_str(content)
#             if not content:
#                 raise ValueError("LLM returned empty AI retrieval summary")

#             return content

#         except Exception as e:
#             print(f"❌ AI summary failed: {e}")

#             fallback_parts: list[str] = []
#             text = _to_clean_str(text)

#             if text:
#                 fallback_parts.append(f"RAW TEXT FALLBACK:\n{text[:2000]}")

#             if tables:
#                 fallback_parts.append("TABLE FALLBACK:")
#                 for i, table in enumerate(tables[:3], start=1):
#                     table = _to_clean_str(table)
#                     fallback_parts.append(f"Table {i}:\n{table[:1500]}")

#             if images:
#                 fallback_parts.append(
#                     f"IMAGE FALLBACK:\nContains {len(images)} image(s), but AI vision analysis failed."
#                 )

#             return "\n\n".join(fallback_parts).strip()

def create_ai_enhanced_summary_async(
    text: str,
    tables: List[str],
) -> str:
    table_text = _join_tables_for_text(tables)
    
    return f""" text_context : {text}

    table_context : {table_text}"""






# -----------------------------
# Process Single Chunk Async
# -----------------------------
async def process_chunk(chunk, index, total, file_metadata):
    print(f"Processing chunk {index + 1}/{total}")

    content_data = separate_content_types(chunk)

    # Generate AI summary only when it adds the most value: tables/images.
    # Text-only chunks keep raw text as the primary content to avoid unnecessary cost.
    # ai_summary = None
    # if content_data["tables"] or content_data["images"]:
    #     ai_summary = await create_ai_enhanced_summary_async(
    #         content_data["text"],
    #         content_data["tables"],
    #     )

    enhanced_content = build_retrieval_content(
        raw_text=content_data["text"],
        tables=content_data["tables"],
    )

    if not enhanced_content:
        raise ValueError("Enhanced content is empty after processing chunk")

    return Document(
        page_content=enhanced_content,
        metadata={
            "id": _safe_get_metadata_value(file_metadata, "id"),
            "title": _safe_get_metadata_value(file_metadata, "course"),
            "school": _safe_get_metadata_value(file_metadata, "school"),
            "file_url": _safe_get_metadata_value(file_metadata, "file_url"),
            "keywords": _safe_get_metadata_value(file_metadata, "keywords"),
            "semester": _safe_get_metadata_value(file_metadata, "semester"),
            "file_name": _safe_get_metadata_value(file_metadata, "file_name"),
            "file_size": _safe_get_metadata_value(file_metadata, "file_size"),
            "created_at": _safe_get_metadata_value(file_metadata, "created_at"),
            "updated_at": _safe_get_metadata_value(file_metadata, "updated_at"),
            "uploaded_by": _safe_get_metadata_value(file_metadata, "uploaded_by"),
            "storage_path": _safe_get_metadata_value(file_metadata, "storage_path"),
            "document_type": _safe_get_metadata_value(file_metadata, "document_type"),
            "effective_from": _safe_get_metadata_value(file_metadata, "effective_from"),
            "effective_till": _safe_get_metadata_value(file_metadata, "effective_till"),
            "issuing_authority": _safe_get_metadata_value(file_metadata, "issuing_authority"),

            # Retrieval/debug metadata
            "raw_text": content_data["text"],
            "table_html": content_data["tables"],
            "image_base64": content_data["images"],
            "orig_elements": content_data["orig_elements"],
            "content_types": content_data["types"],
            "chunk_index": index,
            "chunk_total": total,
        },
    )


# -----------------------------
# Main Async Pipeline
# -----------------------------
async def summarise_chunks_async(chunks, file_metadata):

    tasks = [
        process_chunk(chunk,  i, len(chunks), file_metadata)
        for i, chunk in enumerate(chunks)
    ]

    results = await asyncio.gather(*tasks)

    logger.info("Processed chunks count=%s", len(results))
    return results
