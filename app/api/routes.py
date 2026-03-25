# from app.services.redis_queue import add_to_queue
# from fastapi import APIRouter, Request
# import os
# import logging
# from app.services.supabase_client import supabase
# import httpx


# router = APIRouter()

# UPLOAD_FOLDER = "app/uploads"
# os.makedirs(UPLOAD_FOLDER, exist_ok=True)

# logging.basicConfig(level=logging.INFO)
# http_client = httpx.AsyncClient(timeout=30.0)


# @router.get("/")
# def health_check():
#     return {"status": "running"}

# @router.post("/webhook/new-document")
# async def new_document(request: Request):

#     payload = await request.json()
#     record = payload.get("record", {})

#     file_path = record.get("storage_path")
#     original_filename = record.get("file_name")
#     file_unique_id = record.get("id")

#     if not file_path or not original_filename:
#         return {"status": "missing required fields"}

#     # Only push minimal job data
#     job_data = {
#         "uuid":file_unique_id,
#         "storage_path": file_path,
#         "file_name": original_filename,
#         "record": record
#     }

#     await add_to_queue(job_data)

#     return {"status": "queued"}




import os
import logging
import httpx

from fastapi import APIRouter, Request

from app.services.redis_queue import add_to_queue
from app.services.supabase_client import supabase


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


@router.post("/webhook/new-document")
async def new_document(request: Request):

    try:
        payload = await request.json()
        record = payload.get("record", {})

        file_path = record.get("storage_path")
        original_filename = record.get("file_name")
        file_unique_id = record.get("id")

        logger.info(
            f"Webhook received | file_id={file_unique_id} | file_name={original_filename}"
        )

        if not file_path or not original_filename:
            logger.warning(
                f"Missing required fields | file_id={file_unique_id}"
            )
            return {"status": "missing required fields"}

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
        return {"status": "error"}