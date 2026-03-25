# # RAG logic and orchestration will be implemented here
# from app.workers.document_worker import process_job
# from app.services.redis_queue import pop_from_queue
# from app.utils.chunking import process_file_with_unstructured,create_chunks_by_title
# from app.utils.ai_enhanced_docs import summarise_chunks
# # from langchain_core.documents import Document
# # from datetime import datetime
# import os
# from dotenv import load_dotenv
# from unstructured.staging.base import elements_from_dicts
# import asyncio
# from app.services.qdrant_client import VectorStoreService
# from langchain_openai import OpenAIEmbeddings

# load_dotenv()

# UNSTRUCTURED_API_KEY=os.getenv("UNSTRUCTURED_API_KEY")

# embeddings = OpenAIEmbeddings(
#     model="text-embedding-3-large",
# )

# qudrant_client=VectorStoreService(collection_name="my-collection",embedding_model="text-embedding-3-large")


# async def rag():
#     print("RAG Worker Started...")

#     while True:
#         try:
#             job = await pop_from_queue()
#         except Exception as e:
#             print("❌ Redis connection failed:", str(e))
#             break

#         if job:

#             print("📦 Job received:", job)

#             try:
#                 # 1️⃣ Process & Save file
#                 response,saved_filename,original_filename = await process_job(job)
#                 print("✅ File processed:", saved_filename)


#                 elements_json =  process_file_with_unstructured(response,original_filename,UNSTRUCTURED_API_KEY)
#                 print("partition completed")
#                 print(f"No. of Partitions :{len(elements_json)}")

#                 elements = elements_from_dicts(elements_json)

#                 chunks=create_chunks_by_title(elements)

#                 summarised_chunks = summarise_chunks(chunks,job["record"])
#                 print("created ai summery ")

                
#                 if summarised_chunks:
#                     qudrant_client.add_documents(summarised_chunks)
#                     print("uploaded to qdrant")

#             except Exception as e:
#                 print("error")
#                 print(e)
                
            


#         # try :
#         #     print(f"processed chunks : {len(processed_chunks)}")
#         # except Exception :
#         #     print("Error in summerisation complete")

#         # try:
#         #     qudrant_client.add_documents(processed_chunks)

#         # except Exception:
#         #     print("error while storing embedding ")
        
                




#         else:
#             await asyncio.sleep(1)  # avoid busy loop


# if __name__ == "__main__":  
#     asyncio.run(rag())





import logging
import os
import asyncio
import json
from dotenv import load_dotenv
from unstructured.staging.base import elements_from_dicts

from app.workers.document_worker import process_job
from app.services.redis_queue import pop_from_queue
from app.utils.chunking import process_file_with_unstructured, create_chunks_by_title
from app.utils.ai_enhanced_docs import summarise_chunks
from app.services.qdrant_client import VectorStoreService
from langchain_openai import OpenAIEmbeddings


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
                response, saved_filename, original_filename = await process_job(job)

                logger.info(f"File processed | saved={saved_filename}")

                # 2️⃣ Partition document
                elements_json = process_file_with_unstructured(
                    response,
                    original_filename,
                    UNSTRUCTURED_API_KEY
                )

                logger.info("Partition completed")
                logger.info(f"Number of partitions: {len(elements_json)}")

                # 3️⃣ Convert to elements
                elements = elements_from_dicts(elements_json)

                # 4️⃣ Chunking
                chunks = create_chunks_by_title(elements)

                logger.info(f"Chunks created: {len(chunks)}")





                # 5️⃣ AI summarisation
                summarised_chunks = summarise_chunks(chunks, job["record"])

                logger.info("AI summaries generated")
                # 6️⃣ Store embeddings
                if summarised_chunks:
                    qdrant_client.add_documents(summarised_chunks)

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