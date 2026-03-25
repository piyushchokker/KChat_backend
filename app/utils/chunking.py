from unstructured_client import UnstructuredClient
from unstructured_client.models.operations import CreateJobRequest, DownloadJobOutputRequest
from unstructured_client.models.shared import BodyCreateJob, InputFiles
import json
import time
from unstructured.chunking.title import chunk_by_title

def process_file_with_unstructured(file_bytes,file_name, api_key: str, job_template_id: str = "hi_res_and_enrichment") -> dict:
    """
    Processes a single PDF (or any supported file) using Unstructured API and returns processed JSON output.

    Args:
    - file_path (str): Path to the PDF or file to process.
    - api_key (str): Your Unstructured API key.
    - job_template_id (str): Workflow template to use. Default is "hi_res_and_enrichment".

    Returns:
    - dict: The processed output from Unstructured API.
    """

    # Open the file in binary mode
    # with open(file_path, "rb") as f:
    #     file_bytes = f.read()

    # Initialize Unstructured client
    with UnstructuredClient(api_key_auth=api_key) as client:

        # Step 1: Submit the file as a job
        response = client.jobs.create_job(
            request=CreateJobRequest(
                body_create_job=BodyCreateJob(
                    request_data=json.dumps({"template_id": job_template_id}),
                    input_files=[
                        InputFiles(
                            content=file_bytes,
                            file_name=file_name,
                            content_type="application/pdf"
                        )
                    ]
                )
            )
        )

        job_id = response.job_information.id
        job_input_file_ids = response.job_information.input_file_ids

        # Step 2: Poll until job completes
        while True:
            job_status = client.jobs.get_job(request={"job_id": job_id}).job_information.status
            if job_status in ["COMPLETED", "FAILED"]:
                break
            time.sleep(5)

        if job_status != "COMPLETED":
            raise RuntimeError(f"Job failed with status: {job_status}")

        # Step 3: Download job output
        job_input_file_id = job_input_file_ids[0]
        output_response = client.jobs.download_job_output(
            request=DownloadJobOutputRequest(job_id=job_id, file_id=job_input_file_id)
        )

        return output_response.any  # This is the processed JSON
    
def create_chunks_by_title(elements):
    """Create intelligent chunks using title-based strategy"""
    print("🔨 Creating smart chunks...")
    
    chunks = chunk_by_title(
        elements, # The parsed PDF elements from previous step
        max_characters=3000, # Hard limit - never exceed 3000 characters per chunk
        new_after_n_chars=2400, # Try to start a new chunk after 2400 characters
        combine_text_under_n_chars=500 # Merge tiny chunks under 500 chars with neighbors
    )
    
    print(f"✅ Created {len(chunks)} chunks")
    return chunks

def create_LangchainDocument(chunks,record):
    ...