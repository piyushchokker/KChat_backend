import logging
import os
import asyncio
from dotenv import load_dotenv
from unstructured.staging.base import elements_from_dicts

from app.workers.document_worker import process_job
from app.services.redis_queue import pop_from_queue
from app.utils.chunking import process_file_with_unstructured, create_chunks_by_title
from app.utils.ai_enhanced_docs import summarise_chunks_async
from app.services.qdrant_client2 import VectorStoreService
from langchain_openai import OpenAIEmbeddings
from app.services.supabase_client import SupabaseClient


# ---------------- LOGGING CONFIG ----------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s"
)

logger = logging.getLogger(__name__)
# ------------------------------------------------


load_dotenv()

UNSTRUCTURED_API_KEY = os.getenv("UNSTRUCTURED_API_KEY")

embeddings = OpenAIEmbeddings(
    model="text-embedding-3-large",
)

qdrant_client = VectorStoreService(
    collection_name="my-collection",
    embedding_model="text-embedding-3-large"
)

# ---------------- supabase client ----------------
supabase_client = SupabaseClient()



async def rag():
    logger.info("RAG Worker Started")

    while True:

        try:
            job = await pop_from_queue()

        except Exception:
            logger.exception("Redis connection failed")
            break


        if job:

            logger.info(f"Job received | job_id={job.get('record')}")

            try:
                # 1️⃣ Process & Save file
                response, saved_filename, original_filename, file_unique_id = await process_job(job,supabase_client.client)

                supabase_client.update_document_status(document_id=file_unique_id, status="processing")

                logger.info(f"File processed | saved={saved_filename}")

                # 2️⃣ Partition document
                elements_json = await process_file_with_unstructured(
                    file=response,
                    UNSTRUCTURED_API_KEY=UNSTRUCTURED_API_KEY,
                    file_name=original_filename
                )
                
                supabase_client.update_document_status(document_id=file_unique_id, status="partitioned")

                logger.info("Partition completed")
                logger.info(f"Number of partitions: {len(elements_json)}")

                # 3️⃣ Convert to elements
                elements = elements_from_dicts(elements_json)

                # 4️⃣ Chunking
                chunks = create_chunks_by_title(elements)

                supabase_client.update_document_status(document_id=file_unique_id, status="chunked")

                logger.info(f"Chunks created: {len(chunks)}")



                # 5️⃣ AI summarisation
                summarised_chunks = await summarise_chunks_async(chunks,job['record'])

                supabase_client.update_document_status(document_id=file_unique_id, status="summarised")
                logger.info("AI summaries generated")
                # 6️⃣ Store embeddings
                if summarised_chunks:
                    qdrant_client.add_documents(summarised_chunks)

                    supabase_client.update_document_status(document_id=file_unique_id, status="embedded")

                    logger.info(
                        f"Uploaded to Qdrant | documents={len(summarised_chunks)}"
                    )

                else:
                    logger.warning("No chunks produced after summarisation")


            except Exception:
                logger.exception("Error while processing job")


        else:
            await asyncio.sleep(1)  # prevent busy loop


if __name__ == "__main__":
    asyncio.run(rag())