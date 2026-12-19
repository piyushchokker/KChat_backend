"""Authenticated document API; repository, validation, and queueing stay separate."""

from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid
from datetime import date
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field, model_validator
from typing import Literal

from app.core.config import settings
from app.documents.repository import DocumentActor, DocumentRepositoryError, SupabaseDocumentRepository
from app.documents.queue import enqueue_document_job
from app.services.auth_service import get_authenticated_user_id, verify_supabase_user
from app.services.rate_limit import enforce_rate_limit

logger = logging.getLogger(__name__)
router = APIRouter()
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
ALLOWED_MIME: dict[str, set[str]] = {
    ".pdf": {"application/pdf"},
    ".docx": {"application/vnd.openxmlformats-officedocument.wordprocessingml.document"},
    ".pptx": {"application/vnd.openxmlformats-officedocument.presentationml.presentation"},
    ".xlsx": {"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
    ".doc": {"application/msword"},
    ".txt": {"text/plain"}, ".md": {"text/markdown", "text/plain"},
    ".csv": {"text/csv", "application/csv", "text/plain"},
    ".json": {"application/json", "text/plain"},
    ".jsonl": {"application/x-ndjson", "application/json", "text/plain"},
    ".html": {"text/html"}, ".xml": {"application/xml", "text/xml", "text/plain"},
}
NO_EXPIRY = "NOEXPIRY"


class DocumentPatch(BaseModel):
    title: str | None = Field(default=None, min_length=3, max_length=200)
    visibility: str | None = None
    allow_ai_usage: bool | None = None
    effective_from: str | None = None
    effective_till: str | None = None
    version: str | None = None


class MetadataTypeItem(BaseModel):
    key: str = Field(min_length=1, max_length=80)
    label: str = Field(min_length=1, max_length=120)


class MetadataSchoolItem(BaseModel):
    key: str = Field(min_length=1, max_length=80)
    label: str = Field(min_length=1, max_length=160)


class MetadataCourseItem(BaseModel):
    schoolKey: str = Field(min_length=1, max_length=80)
    key: str = Field(min_length=1, max_length=120)
    label: str = Field(min_length=1, max_length=220)
    level: Literal["UG", "PG", "PhD", "General", "Integrated", "Diploma"]
    maxSemesters: int = Field(ge=0, le=20)


class AdminMetadataOptionsBody(BaseModel):
    documentTypes: list[MetadataTypeItem]
    schools: list[MetadataSchoolItem]
    courses: list[MetadataCourseItem]


def _duplicate(values: list[str]) -> bool:
    return len(values) != len(set(values))


async def _admin_metadata_payload(repository: SupabaseDocumentRepository) -> dict[str, Any]:
    types, _ = await repository.request("GET", "document_types", params={
        "select": "code,name", "order": "created_at.desc",
    })
    schools, _ = await repository.request("GET", "schools", params={
        "select": "code,name", "order": "created_at.desc",
    })
    courses, _ = await repository.request("GET", "courses", params={
        "select": "code,name,academic_level,max_semesters,school_code",
        "order": "created_at.desc",
    })
    return {
        "options": {
            "documentTypes": [{"key": row["code"], "label": row["name"]} for row in types],
            "schools": [{"key": row["code"], "label": row["name"]} for row in schools],
            "courses": [{"schoolKey": row["school_code"], "key": row["code"],
                         "label": row["name"], "level": row.get("academic_level") or "General",
                         "maxSemesters": int(row.get("max_semesters") or 0)} for row in courses],
        },
        "source": "database" if types or schools or courses else "fallback",
    }


async def _replace_metadata_options(repository: SupabaseDocumentRepository,
                                    body: AdminMetadataOptionsBody) -> None:
    type_keys = [item.key.strip() for item in body.documentTypes]
    school_keys = [item.key.strip() for item in body.schools]
    course_keys = [item.key.strip() for item in body.courses]
    if _duplicate(type_keys):
        raise HTTPException(400, "Document type keys must be unique.")
    if _duplicate(school_keys):
        raise HTTPException(400, "School keys must be unique.")
    if _duplicate(course_keys):
        raise HTTPException(400, "Course codes must be unique.")
    if any(item.schoolKey not in set(school_keys) for item in body.courses):
        raise HTTPException(400, "Every course must belong to an existing school.")

    async def upsert(table: str, rows: list[dict[str, Any]]) -> None:
        if rows:
            await repository.request("POST", table, params={"on_conflict": "code"}, payload=rows,
                                     prefer="resolution=merge-duplicates,return=minimal")

    await upsert("document_types", [{"code": item.key.strip(), "name": item.label.strip()}
                                    for item in body.documentTypes])
    await upsert("schools", [{"code": item.key.strip(), "name": item.label.strip()}
                              for item in body.schools])
    await upsert("courses", [{"school_code": item.schoolKey.strip(), "code": item.key.strip(),
                              "name": item.label.strip(), "academic_level": item.level,
                              "max_semesters": item.maxSemesters}
                             for item in body.courses])

    async def delete_stale(table: str, keep: list[str]) -> None:
        current, _ = await repository.request("GET", table, params={"select": "code"})
        stale = [str(row["code"]) for row in current if str(row["code"]) not in keep]
        if stale:
            await repository.request("DELETE", table, params={"code": f"in.({','.join(stale)})"},
                                     prefer="return=minimal")

    # Remove courses before their parent schools. Type/school FK errors are
    # translated to a conflict rather than leaving silent partial UI state.
    await delete_stale("courses", course_keys)
    await delete_stale("document_types", type_keys)
    await delete_stale("schools", school_keys)


class UploadMetadata(BaseModel):
    title: str = Field(min_length=3, max_length=200)
    documentType: str = Field(min_length=1, max_length=80)
    issuingAuthority: str = Field(min_length=2, max_length=120)
    effectiveFrom: str
    effectiveTill: str
    school: str | None = None
    course: str | None = None
    semester: str | None = None

    @model_validator(mode="after")
    def validate_dates(self) -> "UploadMetadata":
        if (self.effectiveFrom == NO_EXPIRY) != (self.effectiveTill == NO_EXPIRY):
            raise ValueError("Both effective dates must be NOEXPIRY, or neither may be.")
        if self.effectiveFrom != NO_EXPIRY:
            try:
                start = date.fromisoformat(self.effectiveFrom)
                end = date.fromisoformat(self.effectiveTill)
            except ValueError as error:
                raise ValueError("Effective dates must use YYYY-MM-DD format.") from error
            if end < start:
                raise ValueError("Effective till must be on or after effective from.")
        return self


def _repository() -> SupabaseDocumentRepository:
    return SupabaseDocumentRepository()


async def _actor(auth: dict[str, Any], repository: SupabaseDocumentRepository) -> DocumentActor:
    try:
        actor = await repository.current_actor(get_authenticated_user_id(auth))
    except DocumentRepositoryError as error:
        raise HTTPException(error.status_code, str(error)) from error
    if not actor.is_allowed or actor.role not in {"student", "registrar", "admin"}:
        raise HTTPException(403, "Forbidden")
    return actor


def _raise_repo(error: DocumentRepositoryError) -> None:
    raise HTTPException(error.status_code, str(error)) from error


async def _queue_document_job(job: dict[str, Any]) -> None:
    try:
        await enqueue_document_job(job)
    except Exception as error:
        raise HTTPException(503, "Unable to queue document processing") from error


async def _scan_file(contents: bytes, filename: str) -> None:
    scan_url = os.getenv("MALWARE_SCAN_URL")
    if not scan_url:
        return
    import httpx

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(scan_url, content=contents, headers={
                "Content-Type": "application/octet-stream",
                "X-File-Name": quote(filename),
            })
    except httpx.HTTPError as error:
        raise HTTPException(503, "Malware scanning service is unavailable") from error
    if not response.is_success:
        raise HTTPException(503, "Malware scanning service rejected the upload")
    try:
        result = response.json()
    except ValueError as error:
        raise HTTPException(503, "Malware scanning service returned an invalid response") from error
    if not isinstance(result, dict) or not isinstance(result.get("clean"), bool):
        raise HTTPException(503, "Malware scanning service returned an invalid response")
    if not result["clean"]:
        raise HTTPException(400, str(result.get("reason") or "File rejected by malware scan"))


def _validate_file_signature(extension: str, data: bytes) -> bool:
    if extension == ".pdf":
        return data.startswith(b"%PDF-")
    if extension in {".docx", ".pptx", ".xlsx"}:
        return data.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"))
    if extension == ".doc":
        return data.startswith(bytes.fromhex("D0CF11E0A1B11AE1"))
    return b"\x00" not in data[:4096]


async def _audit(repository: SupabaseDocumentRepository, actor: DocumentActor,
                 action: str, entity_id: str | None, metadata: dict[str, Any]) -> None:
    try:
        await repository.request("POST", "audit_logs", payload={
            "user_id": actor.id, "action": action, "entity_type": "document",
            "entity_id": entity_id, "metadata": metadata,
        }, prefer="return=minimal")
    except DocumentRepositoryError:
        logger.exception("Document audit write failed action=%s document_id=%s", action, entity_id)


async def _validate_metadata_selection(repository: SupabaseDocumentRepository,
                                       metadata: UploadMetadata) -> None:
    types, _ = await repository.request("GET", "document_types", params={
        "select": "code",
    })
    if types and metadata.documentType not in {str(row["code"]) for row in types}:
        raise HTTPException(400, "Invalid document type selected")
    school_code = (metadata.school or "").strip()
    course_code = (metadata.course or "").strip()
    semester = (metadata.semester or "").strip()
    if not school_code:
        if course_code or semester:
            raise HTTPException(400, "Select a school before choosing course or semester")
        return
    if school_code == "10":
        if course_code or semester:
            raise HTTPException(400, "Course or semester cannot be set for KRMU general documents")
        return
    schools, _ = await repository.request("GET", "schools", params={
        "select": "code", "code": f"eq.{school_code}", "limit": "1",
    })
    if not schools:
        raise HTTPException(400, "Invalid school selected")
    if not course_code:
        if semester:
            raise HTTPException(400, "Semester cannot be set without selecting a course")
        return
    courses, _ = await repository.request("GET", "courses", params={
        "select": "code,max_semesters", "code": f"eq.{course_code}",
        "school_code": f"eq.{school_code}", "limit": "1",
    })
    if not courses:
        raise HTTPException(400, "Invalid course selected for the chosen school")
    if semester:
        try:
            semester_number = int(semester)
        except ValueError as error:
            raise HTTPException(400, "Semester must be a positive number") from error
        if semester_number < 1:
            raise HTTPException(400, "Semester must be a positive number")
        maximum = int(courses[0].get("max_semesters") or 0)
        if maximum and semester_number > maximum:
            raise HTTPException(400, f"Semester cannot exceed {maximum} for the selected course")


@router.post("/documents/upload", status_code=201)
async def upload_document(
    file: UploadFile = File(...),
    metadata: str = Form(...),
    auth: dict[str, Any] = Depends(verify_supabase_user),
    repository: SupabaseDocumentRepository = Depends(_repository),
):
    actor = await _actor(auth, repository)
    if not actor.can_manage_documents:
        raise HTTPException(403, "Only registrars and administrators can upload documents")
    await enforce_rate_limit(
        get_authenticated_user_id(auth), action="document-upload",
        limit=settings.document_upload_rate_limit_per_user,
        window_seconds=settings.document_upload_rate_limit_window_seconds,
    )
    try:
        parsed = UploadMetadata.model_validate_json(metadata)
    except Exception as error:
        raise HTTPException(400, "Invalid document metadata") from error
    try:
        await _validate_metadata_selection(repository, parsed)
    except DocumentRepositoryError as error:
        _raise_repo(error)
    filename = (file.filename or "").strip()
    extension = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if extension not in ALLOWED_MIME:
        raise HTTPException(400, "File type not allowed")
    if extension == ".doc":
        raise HTTPException(400, "Unstructured Transform API v2 does not support legacy .doc; convert the file to .docx and upload it again")
    contents = await file.read(MAX_UPLOAD_BYTES + 1)
    if not contents:
        raise HTTPException(400, "File is empty")
    if len(contents) > MAX_UPLOAD_BYTES:
        raise HTTPException(400, "File size exceeds 50MB limit")
    mime = (file.content_type or "").lower()
    if mime not in {"", "application/octet-stream"} and mime not in ALLOWED_MIME[extension]:
        raise HTTPException(400, "MIME type does not match file extension")
    if not _validate_file_signature(extension, contents):
        raise HTTPException(400, "File signature validation failed")
    await _scan_file(contents, filename)

    effective_from = None if parsed.effectiveFrom == NO_EXPIRY else parsed.effectiveFrom
    effective_till = None if parsed.effectiveTill == NO_EXPIRY else parsed.effectiveTill
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", filename)[:180]
    storage_path = f"{parsed.school or 'general'}/{int(time.time() * 1000)}_{safe_name}"
    document_id = str(uuid.uuid4())
    log_filename = re.sub(r"[\r\n\t]", " ", filename)[:120]
    logger.info("📄 document_id=%s stage=upload status=started file=%s size_bytes=%s",
                document_id, log_filename, len(contents))
    upload_started = time.perf_counter()
    try:
        await repository.upload_object(storage_path, contents, mime or "application/octet-stream")
    except Exception as error:
        logger.exception("❌ document_id=%s stage=supabase_storage_upload status=failed error=%s",
                         document_id, type(error).__name__)
        raise
    logger.info("✅ document_id=%s stage=supabase_storage_upload status=complete elapsed_s=%.3f",
                document_id, time.perf_counter() - upload_started)
    row = {
        "id": document_id, "title": parsed.title, "file_name": filename,
        "file_size": len(contents), "storage_path": storage_path,
        "file_url": f"{repository.base_url}/storage/v1/object/public/documents/{quote(storage_path, safe='/')}",
        "type_code": parsed.documentType, "school_code": parsed.school or None,
        "course_code": parsed.course or None, "semester": parsed.semester or None,
        "effective_from": effective_from, "effective_till": effective_till,
        "issuing_authority": parsed.issuingAuthority, "uploaded_by": actor.id,
    }
    document_created = False
    try:
        inserted, _ = await repository.request("POST", "documents", params={"select": "*"},
                                               payload=row, prefer="return=representation")
        document = inserted[0]
        document_created = True
        logger.info("✅ document_id=%s stage=supabase_metadata_write status=complete", document_id)
        await _queue_document_job({"uuid": document_id, "storage_path": storage_path,
                                   "file_name": filename, "record": document, "attempt": 0})
        logger.info("✅ document_id=%s stage=ingestion_queue status=queued queue=%s",
                    document_id, settings.document_queue_name)
    except Exception as error:
        logger.exception("❌ document_id=%s stage=upload_finalize status=failed error=%s",
                         document_id, type(error).__name__)
        if document_created:
            try:
                await repository.request("DELETE", "documents", params={"id": f"eq.{document_id}"},
                                         prefer="return=minimal")
            except Exception:
                logger.exception("Failed to roll back document row after queue failure id=%s", document_id)
        try:
            await repository.delete_object(storage_path)
        except Exception:
            logger.exception("Failed to clean up uploaded object after document save failure")
        if isinstance(error, DocumentRepositoryError):
            _raise_repo(error)
        raise
    await _audit(repository, actor, "document_uploaded", document_id,
                 {"title": parsed.title, "file_name": filename, "type_code": parsed.documentType})
    return {
        "id": document_id,
        "file": None,
        "metadata": {"title": parsed.title, "type_code": parsed.documentType,
                     "school_code": parsed.school, "course_code": parsed.course,
                     "semester": parsed.semester, "effectiveFrom": parsed.effectiveFrom,
                     "effectiveTill": parsed.effectiveTill, "issuingAuthority": parsed.issuingAuthority},
        "uploadedAt": document.get("created_at"),
        "status": "queued",
    }


@router.get("/documents/upload")
async def list_documents(
    type: str | None = None, school: str | None = None, q: str | None = None,
    course: str | None = None, library: str | None = None,
    visibility: str | None = None, status: str | None = None, year: int | None = None,
    mine: bool = False, all: bool = False, page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    auth: dict[str, Any] = Depends(verify_supabase_user),
    repository: SupabaseDocumentRepository = Depends(_repository),
):
    actor = await _actor(auth, repository)
    student_columns = "id,title,file_name,file_url,file_size,type_code,school_code,course_code,semester,effective_from,effective_till,issuing_authority,created_at,updated_at"
    privileged_columns = f"{student_columns},storage_path,uploaded_by,uploaded_by_user:users!documents_uploaded_by_fkey(name,email)"
    params = {"select": privileged_columns if actor.can_manage_documents else student_columns,
              "order": "created_at.desc"}
    if type:
        params["type_code"] = f"eq.{type}"
    if school:
        params["school_code"] = f"eq.{school}"
    if course:
        params["course_code"] = f"eq.{course}"
    if library:
        params["library_type"] = f"eq.{library}"
    if visibility:
        params["visibility"] = f"eq.{visibility}"
    if year:
        params["and"] = f"(created_at.gte.{year}-01-01T00:00:00Z,created_at.lte.{year}-12-31T23:59:59Z)"
    if mine and actor.can_manage_documents:
        params["uploaded_by"] = f"eq.{actor.id}"
    if q and q.strip():
        term = re.sub(r"[^A-Za-z0-9\s._-]", " ", q.strip())[:100]
        params["or"] = f"(title.ilike.%{term}%,file_name.ilike.%{term}%)"
    offset = (page - 1) * limit
    headers = {"Prefer": "count=exact"}
    if not all:
        headers.update({"Range": f"{offset}-{offset + limit - 1}", "Range-Unit": "items"})
    try:
        rows, response_headers = await repository.request("GET", "documents", params=params, headers=headers)
    except DocumentRepositoryError as error:
        _raise_repo(error)
    count_header = response_headers.get("content-range", "*/0").rsplit("/", 1)[-1]
    total = int(count_header) if count_header.isdigit() else None
    doc_ids = [str(row["id"]) for row in rows]
    if doc_ids:
        try:
            jobs, _ = await repository.request("GET", "file_job", params={
                "select": "id,status", "id": f"in.({','.join(doc_ids)})",
            })
            status_by_id = {str(job["id"]): job.get("status") for job in jobs}
            rows = [{**row, "file_job_status": status_by_id.get(str(row["id"]))} for row in rows]
            if status:
                rows = [row for row in rows if row.get("file_job_status") == status]
        except DocumentRepositoryError:
            rows = [{**row, "file_job_status": None} for row in rows]
    return {"documents": rows, "pagination": {"page": 1 if all else page,
            "limit": len(rows) if all else limit,
            "total": len(rows) if status else total}}


@router.get("/documents/metadata-options")
async def metadata_options(
    auth: dict[str, Any] = Depends(verify_supabase_user),
    repository: SupabaseDocumentRepository = Depends(_repository),
):
    await _actor(auth, repository)
    try:
        types, _ = await repository.request("GET", "document_types", params={
            "select": "code,name", "order": "created_at.desc",
        })
        schools, _ = await repository.request("GET", "schools", params={
            "select": "code,name", "order": "created_at.desc",
        })
        courses, _ = await repository.request("GET", "courses", params={
            "select": "code,name,academic_level,max_semesters,school_code",
            "order": "created_at.desc",
        })
    except DocumentRepositoryError as error:
        _raise_repo(error)
    # Fallback to the consolidated options table used by older deployments.
    if not types and not schools:
        options, _ = await repository.request("GET", "document_metadata_options", params={
            "select": "option_type,option_code,option_label,parent_key,level,max_semesters,sort_order",
            "is_active": "eq.true", "order": "sort_order.asc,option_label.asc",
        })
        types = [{"code": item["option_code"], "name": item["option_label"]}
                 for item in options if item["option_type"] == "document_type"]
        schools = [{"id": item["option_code"], "code": item["option_code"], "name": item["option_label"]}
                   for item in options if item["option_type"] == "school"]
        courses = [{"code": item["option_code"], "name": item["option_label"],
                    "academic_level": item.get("level"), "max_semesters": item.get("max_semesters"),
                    "school_id": item.get("parent_key")}
                   for item in options if item["option_type"] == "course"]
    course_by_school: dict[str, list[dict[str, Any]]] = {}
    for course in courses:
        school_key = str(course.get("school_code") or course.get("parent_key") or "")
        course_by_school.setdefault(school_key, []).append({
            "id": str(course["code"]), "name": course["name"],
            "level": course.get("academic_level") or course.get("level") or "General",
            "maxSemesters": course.get("max_semesters") or 0,
        })
    return {"options": {
        "documentTypes": [{"value": str(item["code"]), "label": item["name"]} for item in types],
        "schools": [{"id": str(item.get("code") or item["id"]), "name": item["name"],
                     "courses": course_by_school.get(str(item.get("code") or item["id"]), [])}
                    for item in schools],
    }}


@router.get("/admin/metadata-options")
async def get_admin_metadata_options(
    response: Response,
    auth: dict[str, Any] = Depends(verify_supabase_user),
    repository: SupabaseDocumentRepository = Depends(_repository),
):
    actor = await _actor(auth, repository)
    if actor.role != "admin":
        raise HTTPException(403, "Forbidden")
    response.headers["Cache-Control"] = "no-store"
    try:
        return await _admin_metadata_payload(repository)
    except DocumentRepositoryError as error:
        _raise_repo(error)


@router.put("/admin/metadata-options")
async def put_admin_metadata_options(
    request: Request,
    auth: dict[str, Any] = Depends(verify_supabase_user),
    repository: SupabaseDocumentRepository = Depends(_repository),
):
    actor = await _actor(auth, repository)
    if actor.role != "admin":
        raise HTTPException(403, "Forbidden")
    try:
        raw_body = await request.json()
        body = AdminMetadataOptionsBody.model_validate(raw_body)
    except Exception as error:
        raise HTTPException(400, "Invalid payload") from error
    try:
        await _replace_metadata_options(repository, body)
        await repository.request("POST", "audit_logs", payload={
            "user_id": actor.id, "action": "document_metadata_catalog_updated_by_admin",
            "entity_type": "document_metadata_catalog", "entity_id": None,
            "metadata": {"document_types": len(body.documentTypes),
                         "schools": len(body.schools), "courses": len(body.courses)},
        }, prefer="return=minimal")
        return await _admin_metadata_payload(repository)
    except DocumentRepositoryError as error:
        if error.status_code == 400:
            raise HTTPException(409, "Metadata options could not be replaced because a value is in use") from error
        _raise_repo(error)


@router.get("/documents/download")
async def download_document(path: str = Query(...), auth: dict[str, Any] = Depends(verify_supabase_user),
                           filename: str | None = None,
                           repository: SupabaseDocumentRepository = Depends(_repository)):
    await _actor(auth, repository)
    if path.startswith("/") or ".." in path.split("/"):
        raise HTTPException(400, "Invalid document storage path")
    try:
        rows, _ = await repository.request("GET", "documents", params={
            "select": "id,storage_path", "storage_path": f"eq.{path}", "limit": "1",
        })
        if not rows:
            raise HTTPException(404, "Document not found")
        signed_url = await repository.signed_download_url(path, filename=filename)
    except DocumentRepositoryError as error:
        _raise_repo(error)
    return RedirectResponse(signed_url, status_code=307)


@router.get("/documents/{document_id}")
async def get_document(document_id: str, auth: dict[str, Any] = Depends(verify_supabase_user),
                       repository: SupabaseDocumentRepository = Depends(_repository)):
    actor = await _actor(auth, repository)
    select = "*" if actor.can_manage_documents else "id,title,file_name,file_url,file_size,type_code,school_code,course_code,semester,effective_from,effective_till,issuing_authority,created_at,updated_at"
    try:
        rows, _ = await repository.request("GET", "documents", params={
            "select": select, "id": f"eq.{document_id}", "limit": "1",
        })
    except DocumentRepositoryError as error:
        _raise_repo(error)
    if not rows:
        raise HTTPException(404, "Document not found")
    return rows[0]


@router.patch("/documents/{document_id}")
async def patch_document(document_id: str, body: DocumentPatch,
                         auth: dict[str, Any] = Depends(verify_supabase_user),
                         repository: SupabaseDocumentRepository = Depends(_repository)):
    actor = await _actor(auth, repository)
    if not actor.can_manage_documents:
        raise HTTPException(403, "Forbidden")
    updates = body.model_dump(exclude_unset=True)
    if not updates:
        raise HTTPException(400, "No document fields to update")
    try:
        rows, _ = await repository.request("PATCH", "documents", params={
            "id": f"eq.{document_id}", "select": "*",
        }, payload=updates, prefer="return=representation")
    except DocumentRepositoryError as error:
        _raise_repo(error)
    if not rows:
        raise HTTPException(404, "Document not found")
    await _audit(repository, actor, "document_updated_by_admin" if actor.role == "admin" else "document_updated",
                 document_id, updates)
    return rows[0]


@router.delete("/documents/{document_id}")
async def delete_document(document_id: str, auth: dict[str, Any] = Depends(verify_supabase_user),
                          repository: SupabaseDocumentRepository = Depends(_repository)):
    actor = await _actor(auth, repository)
    if not actor.can_manage_documents:
        raise HTTPException(403, "Forbidden")
    try:
        rows, _ = await repository.request("GET", "documents", params={
            "select": "id,storage_path", "id": f"eq.{document_id}", "limit": "1",
        })
        if not rows:
            raise HTTPException(404, "Document not found")
        storage_path = rows[0].get("storage_path")
        collection = settings.qdrant_collection_name
        if collection:
            from qdrant_client.http import models
            from app.services.qdrant_service import ensure_rag_document_id_index, get_qdrant_client
            qdrant = get_qdrant_client()
            await ensure_rag_document_id_index(qdrant)
            await qdrant.delete(
                collection_name=collection,
                points_selector=models.FilterSelector(filter=models.Filter(must=[
                    models.FieldCondition(key="metadata.document_id",
                                          match=models.MatchValue(value=document_id)),
                ])),
                wait=True,
            )
        if settings.neo4j_enabled:
            from app.services.graph_rag_service import delete_graph_document

            await delete_graph_document(document_id)
        if storage_path:
            await repository.delete_object(storage_path)
        await repository.request("DELETE", "documents", params={"id": f"eq.{document_id}"}, prefer="return=minimal")
    except DocumentRepositoryError as error:
        _raise_repo(error)
    await _audit(repository, actor, "document_deleted_by_admin" if actor.role == "admin" else "document_deleted",
                 document_id, {"storage_path": storage_path})
    return {"success": True}


