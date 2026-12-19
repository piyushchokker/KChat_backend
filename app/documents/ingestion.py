"""Document extraction, chunking, embedding, and Qdrant indexing."""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import logging
import re
import time
import uuid
from html.parser import HTMLParser
from pathlib import PurePosixPath
from typing import Any, Protocol

from qdrant_client.http import models

from app.core.config import settings
from app.documents.repository import SupabaseDocumentRepository
from app.services.embedding_service import get_openai_client
from app.services.qdrant_service import ensure_rag_collection, get_qdrant_client

logger = logging.getLogger(__name__)


class DocumentTextExtractor(Protocol):
    def extract(self, filename: str, contents: bytes) -> list[tuple[str, int | None]]: ...


class _HTMLTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in {"script", "style", "noscript"}:
            self._skip += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style", "noscript"} and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip and data.strip():
            self.parts.append(data.strip())


class LocalDocumentTextExtractor:
    """Extract text locally; optional format libraries stay out of route modules."""

    def extract(self, filename: str, contents: bytes) -> list[tuple[str, int | None]]:
        extension = PurePosixPath(filename.lower()).suffix
        if extension == ".pdf":
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(contents))
            return [(page.extract_text() or "", index + 1) for index, page in enumerate(reader.pages)]
        if extension == ".docx":
            from docx import Document
            doc = Document(io.BytesIO(contents))
            parts = [paragraph.text for paragraph in doc.paragraphs if paragraph.text.strip()]
            parts.extend(" | ".join(cell.text for row in table.rows for cell in row.cells)
                         for table in doc.tables)
            return [("\n".join(parts), None)]
        if extension == ".pptx":
            from pptx import Presentation
            deck = Presentation(io.BytesIO(contents))
            pages: list[tuple[str, int | None]] = []
            for index, slide in enumerate(deck.slides, start=1):
                lines = [shape.text for shape in slide.shapes if getattr(shape, "has_text_frame", False)
                         and shape.text.strip()]
                for shape in slide.shapes:
                    if getattr(shape, "has_table", False):
                        lines.extend(" | ".join(cell.text for cell in row.cells) for row in shape.table.rows)
                pages.append(("\n".join(lines), index))
            return pages
        if extension == ".xlsx":
            from openpyxl import load_workbook
            workbook = load_workbook(io.BytesIO(contents), read_only=True, data_only=True)
            sheets: list[tuple[str, int | None]] = []
            for sheet in workbook.worksheets:
                rows = [" | ".join(str(value) for value in row if value is not None)
                        for row in sheet.iter_rows(values_only=True)]
                sheets.append((f"Sheet: {sheet.title}\n" + "\n".join(line for line in rows if line.strip()), None))
            return sheets
        if extension == ".doc":
            raise ValueError("Legacy .doc extraction requires the document conversion worker")
        text = contents.decode("utf-8-sig", errors="replace")
        if extension == ".html":
            parser = _HTMLTextParser()
            parser.feed(text)
            text = "\n".join(parser.parts)
        elif extension == ".csv":
            rows = csv.reader(io.StringIO(text))
            text = "\n".join(" | ".join(cell.strip() for cell in row) for row in rows)
        elif extension in {".json", ".jsonl"}:
            if extension == ".json":
                text = json.dumps(json.loads(text), ensure_ascii=False, indent=2)
        elif extension == ".xml":
            text = re.sub(r"<[^>]*>", " ", text)
        return [(text, None)]


def split_text(text: str, *, max_chars: int = 1800, overlap_chars: int = 180) -> list[str]:
    """Deterministic paragraph-first chunking suitable for unit tests."""
    cleaned = re.sub(r"\s+", " ", text or "").strip()
    if not cleaned:
        return []
    chunks: list[str] = []
    start = 0
    while start < len(cleaned):
        end = min(len(cleaned), start + max_chars)
        if end < len(cleaned):
            boundary = cleaned.rfind(". ", start + max_chars // 2, end)
            if boundary > start:
                end = boundary + 1
        chunk = cleaned[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end >= len(cleaned):
            break
        start = max(start + 1, end - overlap_chars)
    return chunks


def _sparse_vector(text: str) -> models.SparseVector:
    frequencies: dict[int, float] = {}
    for token in re.findall(r"[A-Za-z0-9_]+", text.lower()):
        if len(token) < 2:
            continue
        index = int.from_bytes(hashlib.sha1(token.encode("utf-8")).digest()[:4], "little")
        frequencies[index] = frequencies.get(index, 0) + 1
    indices = sorted(frequencies)
    return models.SparseVector(indices=indices, values=[frequencies[index] for index in indices])


class DocumentIngestionProcessor:
    def __init__(self, repository: SupabaseDocumentRepository,
                 extractor: DocumentTextExtractor | None = None):
        self.repository = repository
        if extractor is None:
            from app.documents.extractors import HybridDocumentTextExtractor

            extractor = HybridDocumentTextExtractor()
        self.extractor = extractor

    async def process(self, job: dict[str, Any]) -> int:
        document_id = str(job.get("uuid") or job.get("id") or "")
        path = str(job.get("storage_path") or "")
        filename = str(job.get("file_name") or "")
        if not document_id or not path or not filename:
            raise ValueError("Document job must include id, storage_path, and file_name")
        record = job.get("record") if isinstance(job.get("record"), dict) else {}

        await self.repository.update_processing_status(document_id, "processing")
        logger.info("✅ document_id=%s stage=file_job_status status=processing", document_id)
        stage_started = time.perf_counter()
        try:
            contents = await self.repository.download_object(path)
        except Exception as error:
            logger.exception("❌ document_id=%s stage=supabase_storage_download status=failed error=%s",
                             document_id, type(error).__name__)
            raise
        logger.info("✅ document_id=%s stage=supabase_storage_download status=complete size_bytes=%s elapsed_s=%.3f",
                    document_id, len(contents), time.perf_counter() - stage_started)

        stage_started = time.perf_counter()
        try:
            extracted = await asyncio.to_thread(self.extractor.extract, filename, contents)
        except Exception as error:
            logger.exception("❌ document_id=%s stage=text_extraction status=failed error=%s",
                             document_id, type(error).__name__)
            raise
        logger.info("✅ document_id=%s stage=text_extraction status=complete sections=%s elapsed_s=%.3f",
                    document_id, len(extracted), time.perf_counter() - stage_started)

        stage_started = time.perf_counter()
        logger.info("🔄 document_id=%s stage=chunking status=started", document_id)
        chunks: list[tuple[str, int | None]] = []
        for text, page_number in extracted:
            chunks.extend((chunk, page_number) for chunk in split_text(text))
        if not chunks:
            logger.error("❌ document_id=%s stage=chunking status=failed reason=no_searchable_text", document_id)
            raise ValueError("No searchable text could be extracted from the document")
        logger.info("✅ document_id=%s stage=chunking status=complete source_sections=%s chunks=%s elapsed_s=%.3f",
                    document_id, len(extracted), len(chunks), time.perf_counter() - stage_started)
        await self.repository.update_processing_status(document_id, "chunked")
        logger.info("✅ document_id=%s stage=file_job_status status=chunked", document_id)

        client = get_openai_client()
        model = settings.embedding_model or "text-embedding-3-large"
        vectors: list[list[float]] = []
        embedding_batches = (len(chunks) + 63) // 64
        embedding_started = time.perf_counter()
        logger.info("🔄 document_id=%s stage=embedding status=started provider=openai model=%s chunks=%s batches=%s",
                    document_id, model, len(chunks), embedding_batches)
        for offset in range(0, len(chunks), 64):
            batch = chunks[offset:offset + 64]
            batch_number = offset // 64 + 1
            try:
                response = await client.embeddings.create(model=model, input=[text for text, _ in batch])
            except Exception as error:
                logger.exception("❌ document_id=%s stage=embedding status=failed batch=%s/%s error=%s",
                                 document_id, batch_number, embedding_batches, type(error).__name__)
                raise
            ordered = sorted(response.data, key=lambda item: item.index)
            vectors.extend(item.embedding for item in ordered)
            logger.info("✅ document_id=%s stage=embedding_batch status=complete batch=%s/%s vectors=%s",
                        document_id, batch_number, embedding_batches, len(ordered))
        logger.info("✅ document_id=%s stage=embedding status=complete vectors=%s elapsed_s=%.3f",
                    document_id, len(vectors), time.perf_counter() - embedding_started)

        collection = settings.qdrant_collection_name
        if not collection:
            raise RuntimeError("QDRANT_COLLECTION_NAME is not configured")
        qdrant = get_qdrant_client()
        stage_started = time.perf_counter()
        await ensure_rag_collection(qdrant)
        info = await qdrant.get_collection(collection)
        logger.info("✅ document_id=%s stage=qdrant_collection status=ready collection=%s elapsed_s=%.3f",
                    document_id, collection, time.perf_counter() - stage_started)
        vector_config = info.config.params.vectors
        if isinstance(vector_config, dict):
            dense_name = settings.qdrant_dense_vector_name if settings.qdrant_dense_vector_name in vector_config else next(iter(vector_config))
            sparse_config = info.config.params.sparse_vectors
            sparse_name = settings.qdrant_sparse_vector_name if isinstance(sparse_config, dict) and settings.qdrant_sparse_vector_name in sparse_config else None
        else:
            dense_name, sparse_name = None, None

        points = []
        for index, ((text, page_number), vector) in enumerate(zip(chunks, vectors, strict=True)):
            metadata = {
                "document_id": document_id,
                "id": document_id,
                "title": record.get("title") or filename,
                "file_name": filename,
                "file_url": record.get("file_url"),
                "file_size": record.get("file_size"),
                "storage_path": path,
                "page_number": page_number,
                "type_code": record.get("type_code"),
                "document_type": record.get("type_code"),
                "school_code": record.get("school_code"),
                "school": record.get("school_code"),
                "course_code": record.get("course_code"),
                "course": record.get("course_code"),
                "semester": record.get("semester"),
                "effective_from": record.get("effective_from"),
                "effective_till": record.get("effective_till"),
                "issuing_authority": record.get("issuing_authority"),
                "uploaded_by": record.get("uploaded_by"),
                "raw_text": text,
                "content_types": ["text"],
                "chunk_index": index,
                "chunk_total": len(chunks),
            }
            vector_payload: Any = {dense_name: vector} if dense_name else vector
            if sparse_name:
                vector_payload[sparse_name] = _sparse_vector(text)
            points.append(models.PointStruct(
                id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"kchat:{document_id}:{index}")),
                vector=vector_payload,
                payload={"page_content": text, "text": text, "metadata": metadata},
            ))
        qdrant_batches = (len(points) + 127) // 128
        qdrant_started = time.perf_counter()
        logger.info("🔄 document_id=%s stage=qdrant_upsert status=started collection=%s points=%s batches=%s",
                    document_id, collection, len(points), qdrant_batches)
        for offset in range(0, len(points), 128):
            batch_number = offset // 128 + 1
            batch = points[offset:offset + 128]
            try:
                await qdrant.upsert(collection_name=collection, points=batch, wait=True)
            except Exception as error:
                logger.exception("❌ document_id=%s stage=qdrant_upsert status=failed batch=%s/%s error=%s",
                                 document_id, batch_number, qdrant_batches, type(error).__name__)
                raise
            logger.info("✅ document_id=%s stage=qdrant_upsert_batch status=complete batch=%s/%s points=%s",
                        document_id, batch_number, qdrant_batches, len(batch))
        logger.info("✅ document_id=%s stage=qdrant_upsert status=complete collection=%s points=%s elapsed_s=%.3f",
                    document_id, collection, len(points), time.perf_counter() - qdrant_started)
        if settings.neo4j_enabled:
            from app.services.graph_rag_service import index_document_graph

            graph_started = time.perf_counter()
            await index_document_graph(
                document_id=document_id, filename=filename, chunks=chunks,
                embeddings=vectors, metadata={**record, "storage_path": path},
            )
            logger.info("✅ document_id=%s stage=neo4j_graph_index status=complete chunks=%s elapsed_s=%.3f",
                        document_id, len(chunks), time.perf_counter() - graph_started)
        else:
            logger.warning(
                "document_id=%s stage=neo4j_graph_index status=skipped reason=neo4j_disabled",
                document_id,
            )
        await self.repository.update_processing_status(document_id, "embedded")
        logger.info("✅ document_id=%s stage=file_job_status status=embedded", document_id)
        return len(points)

