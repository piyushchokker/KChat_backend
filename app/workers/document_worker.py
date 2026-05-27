import asyncio
import os

from app.core.resources import get_http_client
from app.services.supabase_client import SupabaseClient


UPLOAD_FOLDER = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'uploads'))
os.makedirs(UPLOAD_FOLDER, exist_ok=True)


async def process_job(job,supabase: SupabaseClient):

    bucket = "documents"
    file_path = job["storage_path"]
    original_filename = job["file_name"]
    file_unique_id = job["uuid"]

    # Generate signed URL (blocking → thread)
    signed_url_resp = await asyncio.to_thread(
        lambda: supabase.storage.from_(bucket).create_signed_url(file_path, 60)
    )

    signed_url = signed_url_resp.get("signedURL")
    if not signed_url:
        return

    client = get_http_client()
    response = await client.get(signed_url)

    if response.status_code != 200:
        return

    filename = f"{file_unique_id}_{original_filename}"


    print(f"Processed: {filename}")
    return response.content,filename,original_filename,file_unique_id
