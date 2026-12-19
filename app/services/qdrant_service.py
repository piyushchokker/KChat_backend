from functools import lru_cache
from qdrant_client import AsyncQdrantClient
from qdrant_client.http import models
from app.core.config import settings


@lru_cache
def get_qdrant_client() -> AsyncQdrantClient:
    if not settings.qdrant_url:
        raise RuntimeError("QDRANT_URL is missing")

    return AsyncQdrantClient(
        url=settings.qdrant_url,
        api_key=settings.qdrant_api_key,
        timeout=30,
    )


async def ensure_rag_collection(client: AsyncQdrantClient | None = None) -> None:
    """Create the configured RAG collection with the schema used by ingestion/retrieval.

    Existing collections are left untouched. This restores the legacy backend's
    create-if-missing behavior while keeping the semantic cache collection separate.
    """
    collection_name = settings.qdrant_rag_collection_name
    if not collection_name:
        raise RuntimeError("QDRANT_RAG_COLLECTION_NAME is not configured")

    qdrant = client or get_qdrant_client()
    if not await qdrant.collection_exists(collection_name):
        try:
            await qdrant.create_collection(
                collection_name=collection_name,
                vectors_config={
                    settings.qdrant_dense_vector_name: models.VectorParams(
                        size=settings.embedding_vector_size,
                        distance=models.Distance.COSINE,
                    )
                },
                sparse_vectors_config={
                    settings.qdrant_sparse_vector_name: models.SparseVectorParams(
                        index=models.SparseIndexParams(on_disk=False),
                    )
                },
            )
        except Exception:
            # Multiple API replicas may provision the collection at the same time.
            if not await qdrant.collection_exists(collection_name):
                raise

    # Qdrant requires payload indexes for filtered deletes/searches on hosted
    # collections. Existing collections may predate this index, so migrate them
    # in-place as well as creating it for new collections.
    await ensure_rag_document_id_index(qdrant)


async def ensure_rag_document_id_index(client: AsyncQdrantClient | None = None) -> None:
    """Ensure exact-match filtering by our nested document ID is supported."""
    collection_name = settings.qdrant_rag_collection_name
    if not collection_name:
        raise RuntimeError("QDRANT_RAG_COLLECTION_NAME is not configured")

    qdrant = client or get_qdrant_client()
    info = await qdrant.get_collection(collection_name)
    if "metadata.document_id" in (info.payload_schema or {}):
        return
    await qdrant.create_payload_index(
        collection_name=collection_name,
        field_name="metadata.document_id",
        field_schema=models.PayloadSchemaType.KEYWORD,
        wait=True,
    )
