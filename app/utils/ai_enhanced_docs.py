import json
from typing import List
from langchain_core.documents import Document
from langchain_core.messages import HumanMessage
from langchain_openai import ChatOpenAI
from dotenv import load_dotenv
import os
import asyncio

load_dotenv()

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
RAG_ROUTER_MODEL = os.getenv("RAG_ROUTER_MODEL")

def separate_content_types(chunk):
    """Analyze what types of content are in a chunk"""
    content_data = {
        'text': chunk.text,
        'tables': [],
        'images': [],
        'types': ['text']
    }
    
    # Check for tables and images in original elements
    if hasattr(chunk, 'metadata') and hasattr(chunk.metadata, 'orig_elements'):
        for element in chunk.metadata.orig_elements:
            element_type = type(element).__name__
            
            # Handle tables
            if element_type == 'Table':
                content_data['types'].append('table')
                table_html = getattr(element.metadata, 'text_as_html', element.text)
                content_data['tables'].append(table_html)
            
            # Handle images
            elif element_type == 'Image':
                if hasattr(element, 'metadata') and hasattr(element.metadata, 'image_base64'):
                    content_data['types'].append('image')
                    content_data['images'].append(element.metadata.image_base64)
    
    content_data['types'] = list(set(content_data['types']))
    return content_data


# -----------------------------
# Async AI Summary
# -----------------------------
async def create_ai_enhanced_summary_async(
    llm,
    text: str,
    tables: List[str],
    images: List[str],
    semaphore: asyncio.Semaphore
) -> str:

    async with semaphore:  # rate limit control
        try:
            prompt_text = f"""
You are creating a searchable description for document content retrieval.

CONTENT TO ANALYZE:
TEXT CONTENT:
{text}
"""

            if tables:
                prompt_text += "TABLES:\n"
                for i, table in enumerate(tables):
                    prompt_text += f"Table {i+1}:\n{table}\n\n"

            prompt_text += """
You are an expert information extractor for Retrieval-Augmented Generation (RAG) systems.
Your task is to convert the given document (text, tables, and any extracted image descriptions) into a clean, structured, and search-optimized semantic summary.

STRICT RULES:
Do NOT copy spelling mistakes, formatting issues, or raw artifacts from the input.
Do NOT preserve noise, broken sentences, or OCR errors.
Normalize language into clear, correct, and professional English.
Focus on meaning, not wording.
Do NOT hallucinate facts not present in the input.
OUTPUT FORMAT (MANDATORY):
1. Key Facts & Data Points

Extract important factual information such as:

Numbers, statistics, metrics
Definitions
Entities (people, places, systems, organizations)
Table insights (if present)
Key outcomes or conclusions
2. Main Topics & Concepts

List the core themes and subject areas covered in the document.
Group related ideas together.

3. Potential User Questions This Content Can Answer

Generate realistic user queries that this document can help answer in a RAG system.
Focus on natural search-style questions, for example:

“What is ...?”
“How does ... work?”
“What are the features of ...?”
4. Visual Content Insights (if applicable)

If tables, charts, or images are present:

Summarize what they represent
Extract patterns, trends, or comparisons
Describe insights in words (do NOT describe visuals literally unless needed)
5. Alternative Search Terms / Keywords

Provide a list of:

Synonyms
Related technical terms
Abbreviations
Alternative phrasings users might search for
FINAL GOAL:

Produce a clean, retrieval-optimized knowledge representation that improves semantic search accuracy in a vector database system.
"""

            message_content = [{"type": "text", "text": prompt_text}]

            for image_base64 in images:
                message_content.append({
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{image_base64}"}
                })

            message = HumanMessage(content=message_content)

            response = await llm.ainvoke([message])
            return response.content

        except Exception as e:
            print(f"❌ AI summary failed: {e}")
            summary = f"{text[:300]}..."
            if tables:
                summary += f" [Contains {len(tables)} table(s)]"
            if images:
                summary += f" [Contains {len(images)} image(s)]"
            return summary


# -----------------------------
# Process Single Chunk Async
# -----------------------------
async def process_chunk(chunk, llm, semaphore, index, total,file_metadata):

    print(f"Processing chunk {index+1}/{total}")

    content_data = separate_content_types(chunk)

    if content_data['tables'] or content_data['images']:
        enhanced_content = await create_ai_enhanced_summary_async(
            llm,
            content_data['text'],
            content_data['tables'],
            content_data['images'],
            semaphore
        )
    else:
        enhanced_content = content_data['text']

    return Document(
        page_content=enhanced_content,
        metadata={
            "id":file_metadata['id'],
            "title":file_metadata['course'],
            "school":file_metadata['school'],
            "file_url":file_metadata['file_url'],
            "keywords":file_metadata['keywords'],
            "semester":file_metadata['semester'],
            "file_name":file_metadata['file_name'],
            "file_size":file_metadata['file_size'],
            "created_at":file_metadata['created_at'],
            "updated_at":file_metadata['updated_at'],
            "uploaded_by":file_metadata['uploaded_by'],
            "storage_path":file_metadata['storage_path'],
            "document_type":file_metadata['document_type'],
            "effective_from":file_metadata['effective_from'],
            "effective_till":file_metadata['effective_till'],
            "issuing_authority":file_metadata['issuing_authority'],

            "raw_text":content_data['text'],
            "table_html": content_data['tables'],
            "image_base64": content_data['images']
            
        }
    )

# -----------------------------
# Main Async Pipeline
# -----------------------------
async def summarise_chunks_async(chunks,file_metadata):

    print("🧠 Processing chunks asynchronously...")

    llm = ChatOpenAI(
    model=RAG_ROUTER_MODEL,
    temperature=0,
    api_key=OPENAI_API_KEY
)

    # Control concurrency (IMPORTANT)
    semaphore = asyncio.Semaphore(5)  # tune this (3–10 safe range)

    tasks = [
        process_chunk(chunk, llm, semaphore, i, len(chunks),file_metadata)
        for i, chunk in enumerate(chunks)
    ]

    results = await asyncio.gather(*tasks)

    print(f"✅ Processed {len(results)} chunks")
    return results
