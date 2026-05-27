import os
import logging
import time
import asyncio
from typing import Optional
import json

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from app.core.resources import get_redis, get_supabase, get_vector_store

from app.services.redis_queue import add_to_queue
from app.services.redis_queue import add_to_queue_named, SEMANTIC_CACHE_QUEUE_NAME


# ---------- LOGGER ----------
logger = logging.getLogger(__name__)
# ----------------------------


router = APIRouter()

UPLOAD_FOLDER = "app/uploads"
os.makedirs(UPLOAD_FOLDER, exist_ok=True)


def _first(payload: dict, keys: list[str]):
    for k in keys:
        if k in payload and payload.get(k) is not None:
            return payload.get(k)
    return None


def _unauthorized() -> JSONResponse:
    return JSONResponse(status_code=401, content={"status": "unauthorized"})


def _check_webhook_secret(request: Request) -> Optional[JSONResponse]:
    expected = os.getenv("SUPABASE_WEBHOOK_SECRET")
    provided = request.headers.get("x-webhook-secret")

    if expected:
        if not provided or provided != expected:
            logger.warning("Webhook rejected due to invalid secret")
            return _unauthorized()
        return None

    # Secret not configured: allow only for local/dev, and warn loudly.
    app_env = os.getenv("APP_ENV") or os.getenv("ENV") or "development"
    if str(app_env).lower() in ("prod", "production"):
        logger.error("SUPABASE_WEBHOOK_SECRET is not configured in production; rejecting webhook")
        return _unauthorized()

    logger.warning("SUPABASE_WEBHOOK_SECRET is not set; allowing webhook in non-production env=%s", app_env)
    return None


def _truncate(s: Optional[str], n: int) -> Optional[str]:
    if not isinstance(s, str):
        return None
    s = s.strip()
    if len(s) <= n:
        return s
    return s[:n] + "..."


def _sanitize_for_log(obj):
    """
    Prevent logging secrets / huge payloads.
    """
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            lk = str(k).lower()
            if lk in ("authorization", "x-webhook-secret", "supabase_key", "supabase_service_role", "api-key"):
                out[k] = "[redacted]"
            elif lk in ("answer",):
                # Don't log full answers; log length and a short preview.
                if isinstance(v, str):
                    out[k] = {"len": len(v), "preview": _truncate(v, 200)}
                else:
                    out[k] = {"len": None, "preview": None}
            elif lk in ("query", "normalized_query"):
                out[k] = _truncate(v, 200) if isinstance(v, str) else v
            else:
                out[k] = _sanitize_for_log(v)
        return out
    if isinstance(obj, list):
        return [_sanitize_for_log(x) for x in obj[:20]]
    if isinstance(obj, str):
        return _truncate(obj, 500)
    return obj


def _ms(start: float) -> int:
    return int((time.perf_counter() - start) * 1000)


@router.get("/")
def health_check():
    logger.info("Health check endpoint called")
    return {"message": "Backend API is running."}


@router.get("/health/deps")
async def health_deps():
    """
    Lightweight runtime dependency checks.

    - Qdrant: VectorStoreService.health_check()
    - Redis: PING
    - Supabase: minimal SELECT against SUPABASE_HEALTH_TABLE (default: file_job)
    """
    results: dict[str, object] = {"status": "ok", "deps": {}}

    qdrant_start = time.perf_counter()
    try:
        ok = await asyncio.to_thread(get_vector_store().health_check)
        results["deps"]["qdrant"] = {"ok": bool(ok), "latency_ms": _ms(qdrant_start)}
        if not ok:
            results["status"] = "degraded"
    except Exception as e:
        results["deps"]["qdrant"] = {"ok": False, "latency_ms": _ms(qdrant_start), "error": str(e)[:300]}
        results["status"] = "degraded"

    redis_start = time.perf_counter()
    try:
        r = get_redis()
        pong = await r.ping()
        results["deps"]["redis"] = {"ok": bool(pong), "latency_ms": _ms(redis_start)}
        if not pong:
            results["status"] = "degraded"
    except Exception as e:
        results["deps"]["redis"] = {"ok": False, "latency_ms": _ms(redis_start), "error": str(e)[:300]}
        results["status"] = "degraded"

    supabase_start = time.perf_counter()
    table = os.getenv("SUPABASE_HEALTH_TABLE", "file_job")
    try:
        def _probe() -> None:
            get_supabase().client.table(table).select("id").limit(1).execute()

        await asyncio.to_thread(_probe)
        results["deps"]["supabase"] = {"ok": True, "latency_ms": _ms(supabase_start), "table": table}
    except Exception as e:
        results["deps"]["supabase"] = {"ok": False, "latency_ms": _ms(supabase_start), "table": table, "error": str(e)[:300]}
        results["status"] = "degraded"

    return results


@router.post("/new-document")
async def new_document(request: Request):

    try:
        payload = await request.json()

        # Accept both Supabase webhook shape ({"record": {...}})
        # and direct Postman payloads ({...}).
        record = payload.get("record") if isinstance(payload, dict) else None
        if not isinstance(record, dict):
            record = payload if isinstance(payload, dict) else {}

        file_path = record.get("storage_path")
        original_filename = record.get("file_name")
        file_unique_id = record.get("id") or record.get("file_id") or record.get("uuid")

        logger.info(
            f"Webhook received | file_id={file_unique_id} | file_name={original_filename}"
        )

        missing_fields = []
        if not file_unique_id:
            missing_fields.append("id")
        if not file_path:
            missing_fields.append("storage_path")
        if not original_filename:
            missing_fields.append("file_name")

        if missing_fields:
            logger.warning(
                f"Missing required fields {missing_fields} | file_id={file_unique_id}"
            )
            return JSONResponse(
                status_code=400,
                content={
                    "status": "missing required fields",
                    "missing_fields": missing_fields,
                },
            )

        # push minimal job data to worker queue
        job_data = {
            "uuid": file_unique_id,
            "storage_path": file_path,
            "file_name": original_filename,
            "record": record,
        }

        await add_to_queue(job_data)

        logger.info(
            f"Job queued successfully | file_id={file_unique_id}"
        )

        return {"status": "queued"}

    except Exception:
        logger.exception("Webhook processing failed")
        return JSONResponse(status_code=500, content={"status": "error"})


@router.post("/delete-document")
async def delete_document(request: Request):
    try:


        print("Delete document endpoint called")
        payload = await request.json()

        print(payload)
        file_unique_id = payload.get("id") or payload.get("file_id") or payload.get("uuid")

        print(f"Delete request received | file_id={file_unique_id}")

        get_vector_store().delete_file(file_unique_id)


        print()

        if not file_unique_id:
            logger.warning("Missing required field 'id'")
            return JSONResponse(
                status_code=400,
                content={
                    "status": "missing required field",
                    "field": "id"
                }
            )

        # Implement document deletion logic here





        # For example, delete from storage and database

        logger.info(f"Document deleted | file_id={file_unique_id}")
        return {"status": "deleted"}

    except Exception:
        logger.exception("Error while deleting document")
        return JSONResponse(status_code=500, content={"status": "error"})


@router.post("/cache-query")
async def cache_query_webhook(request: Request):
    """
    Supabase Database Webhook receiver for INSERTs on public.cached_quries.
    Works with Supabase's default webhook JSON shape.
    """
    auth_error = _check_webhook_secret(request)
    if auth_error is not None:
        return auth_error

    try:
        payload = await request.json()
        if not isinstance(payload, dict):
            return JSONResponse(status_code=400, content={"status": "bad_request", "reason": "invalid_json"})

        # Debug logging of incoming webhook payload (sanitized).
        if os.getenv("WEBHOOK_DEBUG_LOG_PAYLOAD", "true").lower() in ("1", "true", "yes", "on"):
            try:
                logger.info(
                    "cache-query webhook received | headers=%s",
                    json.dumps(_sanitize_for_log(dict(request.headers)), ensure_ascii=True),
                )
                logger.info(
                    "cache-query webhook received | payload=%s",
                    json.dumps(_sanitize_for_log(payload), ensure_ascii=True),
                )
                if os.getenv("WEBHOOK_DEBUG_PRINT", "false").lower() in ("1", "true", "yes", "on"):
                    print("cache-query webhook received headers=", json.dumps(_sanitize_for_log(dict(request.headers)), ensure_ascii=True))
                    print("cache-query webhook received payload=", json.dumps(_sanitize_for_log(payload), ensure_ascii=True))
            except Exception:
                logger.exception("Failed to log webhook payload (sanitized)")

        event_type = _first(payload, ["type", "eventType", "event_type", "event"])
        table = _first(payload, ["table", "table_name", "tablename"])
        schema = _first(payload, ["schema", "schema_name"]) or "public"

        # Supabase default payload uses "record" for the new row.
        record = _first(payload, ["record", "new_record", "new", "row"])
        if record is None and isinstance(payload.get("data"), dict):
            record = _first(payload["data"], ["record", "new_record", "new", "row"])

        if not isinstance(record, dict):
            return JSONResponse(status_code=400, content={"status": "bad_request", "reason": "missing_record"})

        logger.info(
            "cache-query webhook parsed | event=%s table=%s schema=%s record_id=%s query_preview=%s answer_len=%s",
            event_type,
            table,
            schema,
            record.get("id"),
            _truncate(record.get("query"), 120),
            len(record.get("answer")) if isinstance(record.get("answer"), str) else None,
        )

        if table != "cached_quries":
            logger.info("Webhook skipped (wrong table) table=%s schema=%s", table, schema)
            return {"status": "skipped", "reason": "wrong_table", "table": table, "schema": schema}

        if str(event_type).upper() != "INSERT":
            logger.info("Webhook skipped (unsupported event) event=%s table=%s", event_type, table)
            return {"status": "skipped", "reason": "unsupported_event", "event": event_type, "table": table}

        row_id = record.get("id")
        if not row_id:
            return JSONResponse(status_code=400, content={"status": "bad_request", "reason": "missing_id"})

        # Enqueue for background processing (Redis worker) to keep webhook fast and resilient.
        await add_to_queue_named(
            SEMANTIC_CACHE_QUEUE_NAME,
            {
                "cached_query_id": str(row_id),
                "event": "INSERT",
                "table": "cached_quries",
                "schema": schema,
                "attempt": 0,
            },
        )
        logger.info("Semantic cache job queued id=%s queue=%s", row_id, SEMANTIC_CACHE_QUEUE_NAME)
        return {"status": "queued", "id": str(row_id)}

    except Exception:
        logger.exception("cache-query webhook processing failed")
        return JSONResponse(status_code=500, content={"status": "error"})
