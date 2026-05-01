from unstructured.chunking.title import chunk_by_title
import json
import os
import asyncio
from unstructured_client import UnstructuredClient
from unstructured_client.models import operations, shared


UNSTRUCTURED_API_URL = os.getenv(
    "UNSTRUCTURED_API_URL", "https://platform.unstructuredapp.io"
)

OUTPUT_FILE = "./output/results.json"


async def create_job(client : UnstructuredClient, file, file_name):
    job_config = {
        "job_nodes": [
            {
                "name": "Partitioner",
                "type": "partition",
                "subtype": "unstructured_api",
                "settings": {
                    "strategy": "hi_res",
                    "is_dynamic": True,
                    "include_page_breaks": True,
                    "infer_table_structure": True,
                    "exclude_elements": [],
                    "coordinates": False,
                    "extract_image_block_types": ["Image", "Table"],
                },
            }
        ],
    }

    response = await client.jobs.create_job_async(
        request=operations.CreateJobRequest(
            body_create_job=shared.BodyCreateJob(
                request_data=json.dumps(job_config),
                input_files=[
                    shared.InputFiles(
                        content=file,
                        file_name=file_name,
                        content_type="application/pdf",
                    )
                ],
            )
        )
    )

    return response.job_information


async def wait_for_completion(client : UnstructuredClient , job_id):
    start = asyncio.get_event_loop().time()

    while True:
        res = await client.jobs.get_job_async(
            request=operations.GetJobRequest(job_id=job_id)
        )

        status = res.job_information.status
        elapsed = int(asyncio.get_event_loop().time() - start)

        print(f"Status: {status} ({elapsed}s)", end="\r")

        if status == "COMPLETED":
            print(f"\n✅ Completed in {elapsed}s")
            return

        if status in ["FAILED", "CANCELLED"]:
            raise Exception(f"Job {status}")

        await asyncio.sleep(2)   # non-blocking sleep


async def download_results(client : UnstructuredClient, job_id, file_id):
    response = await client.jobs.download_job_output_async(
        request=operations.DownloadJobOutputRequest(
            job_id=job_id,
            file_id=file_id
        )
    )
    return response.any


async def process_file_with_unstructured(file,file_name,UNSTRUCTURED_API_KEY):
    # read file (sync is fine for single file)

    async with UnstructuredClient(
        api_key_auth=UNSTRUCTURED_API_KEY,
        server_url=UNSTRUCTURED_API_URL
    ) as client:

        # STEP 1: create job
        job_info = await create_job(client, file=file, file_name=file_name)

        job_id = job_info.id
        file_id = job_info.input_file_ids[0]

        print(f"Job created: {job_id}")

        # STEP 2: wait async
        await wait_for_completion(client, job_id)

        # STEP 3: download
        result = await download_results(client, job_id, file_id)

        # save
        os.makedirs(os.path.dirname(OUTPUT_FILE), exist_ok=True)
        with open(OUTPUT_FILE, "w") as f:
            json.dump(result, f, indent=2)

        print(f"Saved → {OUTPUT_FILE}")

        return result


    
def create_chunks_by_title(elements):
    """Create intelligent chunks using title-based strategy"""
    print("🔨 Creating smart chunks...")
    
    chunks = chunk_by_title(
        elements, # The parsed PDF elements from previous step
        max_characters=1500, # Hard limit - never exceed 1500 characters per chunk
        new_after_n_chars=1200, # Try to start a new chunk after 1200 characters
        combine_text_under_n_chars=200 # Merge tiny chunks under 200 chars with neighbors
    )
    
    print(f"✅ Created {len(chunks)} chunks")
    return chunks

def create_LangchainDocument(chunks,record):
    ...