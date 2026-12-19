"""Optional remote document parsing used for scanned PDFs and supported images.

The default ingestion path remains local. The Unstructured client is used when the
local parser cannot extract searchable text; its network behavior can be replaced
with a fake in unit tests.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from app.documents.ingestion import DocumentTextExtractor, LocalDocumentTextExtractor
from app.core.config import settings

logger = logging.getLogger(__name__)
TRANSFORM_V2_SUPPORTED_EXTENSIONS = frozenset({
    ".pdf", ".docx", ".pptx", ".png", ".jpg", ".jpeg", ".tiff", ".bmp", ".heic",
})


class RemoteUnstructuredExtractor:
    """Uses Unstructured Transform API v2 for scanned or otherwise unextractable files."""

    def __init__(self, *, api_key: str | None = None, server_url: str | None = None,
                 timeout_seconds: int = 900, poll_seconds: float = 2):
        self.api_key = api_key or settings.unstructured_api_key or None
        self.server_url = (server_url or settings.unstructured_api_url).rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.poll_seconds = poll_seconds

    def extract(self, filename: str, contents: bytes) -> list[tuple[str, int | None]]:
        if not self.api_key:
            raise RuntimeError("UNSTRUCTURED_API_KEY is required for remote document parsing")
        return asyncio.run(self._extract_async(filename, contents))

    async def _extract_async(self, filename: str, contents: bytes) -> list[tuple[str, int | None]]:
        extension = PurePosixPath(filename.lower()).suffix
        log_filename = re.sub(r"[\r\n\t]", " ", PurePosixPath(filename).name)[:120]
        if extension == ".doc":
            raise ValueError(
                "Unstructured Transform API v2 supports .docx, not legacy .doc files; convert this file to .docx."
            )
        content_type = {
            ".pdf": "application/pdf",
            ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".tiff": "image/tiff", ".bmp": "image/bmp", ".heic": "image/heic",
        }.get(extension, "application/octet-stream")
        if extension not in TRANSFORM_V2_SUPPORTED_EXTENSIONS:
            raise ValueError(f"Unstructured Transform API v2 does not support remote extraction for {extension or 'this file type'}")

        # Use the documented asynchronous mode so large OCR parses never keep
        # the ingestion worker waiting on one long HTTP response.
        headers = {"unstructured-api-key": self.api_key or "", "Prefer": "wait=0"}
        timeout = httpx.Timeout(self.timeout_seconds, connect=min(10, self.timeout_seconds))
        parse_started = time.monotonic()
        logger.info("📤 stage=unstructured_parse_upload status=started file=%s size_bytes=%s profile=best output=elements",
                    log_filename, len(contents))
        async with httpx.AsyncClient(timeout=timeout) as client:
            try:
                response = await client.post(
                    f"{self.server_url}/api/v2/parse",
                    headers=headers,
                    params=[("include", "table_html")],
                    data={"output": "elements", "profile": "best"},
                    files={"input": (filename, contents, content_type)},
                )
                response.raise_for_status()
            except Exception as error:
                logger.exception("❌ stage=unstructured_parse_upload status=failed file=%s error=%s",
                                 log_filename, type(error).__name__)
                raise
            payload = response.json()
            if not isinstance(payload, dict):
                raise RuntimeError("Unstructured Transform v2 returned an invalid parse response")
            logger.info("✅ stage=unstructured_parse_response status=received file=%s http_status=%s elapsed_s=%.3f",
                        log_filename, response.status_code, time.monotonic() - parse_started)
            result = await self._wait_for_result(
                client, response, payload, headers,
                file_name=log_filename, started=parse_started,
            )

        elements = result.get("elements")
        if not isinstance(elements, list):
            markdown = result.get("markdown")
            if isinstance(markdown, str) and markdown.strip():
                return [(markdown.strip(), None)]
            raise RuntimeError("Unstructured Transform v2 returned neither elements nor markdown")

        extracted: list[tuple[str, int | None]] = []
        for item in elements:
            if not isinstance(item, dict):
                continue
            text = item.get("text")
            metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
            table_html = metadata.get("text_as_html")
            if isinstance(table_html, str) and table_html.strip():
                text = f"{text or ''}\n{table_html}"
            if isinstance(text, str) and text.strip():
                page = metadata.get("page_number")
                try:
                    page_number = int(page) if page is not None else None
                except (TypeError, ValueError):
                    page_number = None
                extracted.append((text.strip(), page_number))
        if not extracted:
            raise RuntimeError("Unstructured Transform v2 extracted no searchable text")
        logger.info("✅ stage=unstructured_parse_result status=downloaded file=%s elements=%s pages=%s elapsed_s=%.3f",
                    log_filename, len(extracted), len({page for _, page in extracted if page is not None}),
                    time.monotonic() - parse_started)
        return extracted

    async def _wait_for_result(
        self,
        client: httpx.AsyncClient,
        response: httpx.Response,
        payload: dict[str, Any],
        headers: dict[str, str],
        *,
        file_name: str,
        started: float,
    ) -> dict[str, Any]:
        status = str(payload.get("status") or "").lower()
        if response.status_code != 202 and status not in {"queued", "processing"}:
            if status in {"failed", "cancelled"}:
                logger.error("❌ stage=unstructured_parse status=%s file=%s", status, file_name)
                raise RuntimeError(f"Unstructured Transform parse {status}: {payload.get('error') or 'no details'}")
            result = payload.get("result")
            completed = result if isinstance(result, dict) else payload
            logger.info("✅ stage=unstructured_parse status=complete file=%s job_id=%s elapsed_s=%.3f",
                        file_name, completed.get("id") or payload.get("id") or "n/a",
                        time.monotonic() - started)
            return completed

        reference = response.headers.get("Location") or payload.get("poll_url")
        if not reference and payload.get("id"):
            reference = f"/api/v2/jobs/{payload['id']}"
        if not isinstance(reference, str) or not reference.strip():
            raise RuntimeError("Unstructured Transform accepted the parse but returned no job URL")

        poll_url = urljoin(f"{self.server_url}/", reference)
        base = urlparse(self.server_url)
        target = urlparse(poll_url)
        if (target.scheme, target.netloc) != (base.scheme, base.netloc):
            raise RuntimeError("Unstructured Transform returned a job URL outside the configured API host")

        deadline = time.monotonic() + self.timeout_seconds
        poll_attempt = 0
        job_id = payload.get("id") or urlparse(poll_url).path.rstrip("/").rsplit("/", 1)[-1]
        logger.info("⏳ stage=unstructured_job_poll status=started file=%s job_id=%s interval_s=%s",
                    file_name, job_id, self.poll_seconds)
        while time.monotonic() < deadline:
            await asyncio.sleep(self.poll_seconds)
            poll_attempt += 1
            try:
                poll_response = await client.get(poll_url, headers=headers)
                poll_response.raise_for_status()
            except Exception as error:
                logger.exception("❌ stage=unstructured_job_poll status=request_failed file=%s job_id=%s attempt=%s error=%s",
                                 file_name, job_id, poll_attempt, type(error).__name__)
                raise
            job = poll_response.json()
            if not isinstance(job, dict):
                raise RuntimeError("Unstructured Transform returned an invalid job response")
            job_status = str(job.get("status") or "").lower()
            logger.info("🔁 stage=unstructured_job_poll file=%s job_id=%s attempt=%s status=%s elapsed_s=%.1f",
                        file_name, job_id, poll_attempt, job_status or "unknown",
                        time.monotonic() - started)
            if job_status in {"failed", "cancelled"}:
                logger.error("❌ stage=unstructured_parse status=%s file=%s job_id=%s", job_status, file_name, job_id)
                raise RuntimeError(f"Unstructured Transform parse {job_status}: {job.get('error') or 'no details'}")
            if job_status in {"completed", "completed_with_warnings"}:
                result = job.get("result")
                if isinstance(result, dict):
                    logger.info("✅ stage=unstructured_parse_result status=downloaded file=%s job_id=%s elapsed_s=%.3f",
                                file_name, job_id, time.monotonic() - started)
                    return result
                if job.get("elements") is not None or job.get("markdown") is not None:
                    logger.info("✅ stage=unstructured_parse_result status=downloaded file=%s job_id=%s elapsed_s=%.3f",
                                file_name, job_id, time.monotonic() - started)
                    return job
                raise RuntimeError("Unstructured Transform completed without a parse result")
        raise TimeoutError("Unstructured Transform parse exceeded its time limit")


class HybridDocumentTextExtractor:
    """Local-first extraction with optional Transform fallback for supported scans."""

    def __init__(self, local: DocumentTextExtractor | None = None,
                 remote: DocumentTextExtractor | None = None):
        self.local = local or LocalDocumentTextExtractor()
        self.remote = remote or RemoteUnstructuredExtractor()

    def extract(self, filename: str, contents: bytes) -> list[tuple[str, int | None]]:
        extension = PurePosixPath(filename.lower()).suffix
        try:
            local_result = self.local.extract(filename, contents)
        except (ValueError, ImportError, NotImplementedError):
            local_result = []
        searchable_chars = sum(len(text.strip()) for text, _ in local_result)
        likely_partial_pdf = (
            extension == ".pdf" and bool(local_result)
            and searchable_chars < max(120, len(local_result) * 80)
        )
        if local_result and any(text.strip() for text, _ in local_result) and not (
            likely_partial_pdf and settings.unstructured_api_key
        ):
            logger.info("✅ stage=local_extraction status=complete file=%s sections=%s",
                        re.sub(r"[\r\n\t]", " ", PurePosixPath(filename).name)[:120], len(local_result))
            return local_result
        if extension == ".doc":
            raise ValueError(
                "Unstructured Transform API v2 does not support legacy .doc; convert the file to .docx."
            )
        if settings.unstructured_api_key and extension in TRANSFORM_V2_SUPPORTED_EXTENSIONS:
            logger.info("↪ stage=local_extraction status=partial_or_no_text file=%s next=unstructured_transform_v2",
                        re.sub(r"[\r\n\t]", " ", PurePosixPath(filename).name)[:120])
            return self.remote.extract(filename, contents)
        logger.warning("⚠️ stage=text_extraction status=empty file=%s remote_fallback=%s",
                       re.sub(r"[\r\n\t]", " ", PurePosixPath(filename).name)[:120],
                       "disabled" if not settings.unstructured_api_key else "unsupported_file_type")
        return local_result
