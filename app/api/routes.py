import os
import logging
import httpx

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from app.services.qdrant_client2 import VectorStoreService

from app.services.redis_queue import add_to_queue



vector_store = VectorStoreService(
    collection_name="my-collection",
)

# ---------- LOGGER ----------
logger = logging.getLogger(__name__)
# ----------------------------


router = APIRouter()

UPLOAD_FOLDER = "app/uploads"
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

http_client = httpx.AsyncClient(timeout=30.0)


@router.get("/")
def health_check():
    logger.info("Health check endpoint called")
    return {"status": "running"}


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

        vector_store.delete_file(file_unique_id)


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