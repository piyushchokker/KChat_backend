import os
import logging
import uuid
import hashlib
from typing import List, Optional, Tuple

from qdrant_client import QdrantClient
from qdrant_client.models import (
    Distance,
    VectorParams,
    HnswConfigDiff,
    SparseVectorParams,
    SparseIndexParams,
    FilterSelector,
    Filter,
    FieldCondition,
    MatchValue
)
from qdrant_client.http.exceptions import UnexpectedResponse

from langchain_qdrant import QdrantVectorStore,FastEmbedSparse, RetrievalMode
from langchain_openai import OpenAIEmbeddings
from langchain_core.documents import Document
from tenacity import retry, stop_after_attempt, wait_exponential
from qdrant_client.models import ScalarQuantization, ScalarQuantizationConfig
from qdrant_client.models import OptimizersConfigDiff


# Configure logger
logger = logging.getLogger(__name__)

class VectorStoreService():
    def __init__(
        self,
        collection_name: Optional[str] = None,
        embedding_model: Optional[str] = None,
        vector_size: int = 3072,  # text-embedding-3-large
        
        enable_on_disk = None,
        enable_quantization = None,
        enable_optimizers = None,
        enable_on_disk_payload = None,
    ):
        # 1. Fail fast on missing credentials
        self.url = os.getenv("QDRANT_URL")
        self.api_key = os.getenv("QDRANT_API_KEY")
        if not self.url or not self.api_key:
            raise ValueError("QDRANT_URL and QDRANT_API_KEY must be set in the environment.")

        self.collection_name = collection_name or os.getenv("QDRANT_COLLECTION", "default_collection")
        self.embedding_model = embedding_model or os.getenv("EMBEDDING_MODEL", "text-embedding-3-large")
        self.vector_size = vector_size
        self.client_timeout = float(os.getenv("QDRANT_CLIENT_TIMEOUT_SECONDS", "60"))
        self.upsert_timeout = int(os.getenv("QDRANT_UPSERT_TIMEOUT_SECONDS", "180"))
        self.upload_batch_size = max(1, int(os.getenv("QDRANT_UPLOAD_BATCH_SIZE", "24")))

        # Performance tuning (defaults are configurable via env)
        # For blazing-fast search, prefer in-RAM vectors/payload and (optionally) quantization in RAM.
        def _env_bool(name: str, default: str) -> bool:
            return os.getenv(name, default).lower() in ("1", "true", "yes", "on")

        self.enable_on_disk = _env_bool("QDRANT_ON_DISK_VECTORS", "false") if enable_on_disk is None else bool(enable_on_disk)
        self.enable_on_disk_payload = _env_bool("QDRANT_ON_DISK_PAYLOAD", "false") if enable_on_disk_payload is None else bool(enable_on_disk_payload)
        self.enable_quantization = _env_bool("QDRANT_ENABLE_QUANTIZATION", "true") if enable_quantization is None else bool(enable_quantization)
        self.enable_optimizers = _env_bool("QDRANT_ENABLE_OPTIMIZERS", "false") if enable_optimizers is None else bool(enable_optimizers)

        self.hnsw_m = int(os.getenv("QDRANT_HNSW_M", "32"))
        self.hnsw_ef_construct = int(os.getenv("QDRANT_HNSW_EF_CONSTRUCT", "256"))
        self.quantile = float(os.getenv("QDRANT_QUANTILE", "0.99"))
        self.quant_always_ram = _env_bool("QDRANT_QUANT_ALWAYS_RAM", "true")

        # Hybrid retrieval is slower than dense-only (extra sparse embedding + scoring).
        # Make it configurable so you can trade quality vs latency.
        self.retrieval_mode = os.getenv("QDRANT_RETRIEVAL_MODE", "HYBRID").upper()

        try:
            self.client = self._init_client()
            self._ensure_collection()
            self.vector_store = self._init_langchain_store()
            logger.info(f"VectorStoreService initialized for collection: {self.collection_name}")
        except Exception as e:
            logger.error(f"Failed to initialize VectorStoreService: {e}")
            raise

    # -------------------------
    # Initialization
    # -------------------------

    def _init_client(self) -> QdrantClient:
        return QdrantClient(
            url=self.url,
            api_key=self.api_key,
            timeout=self.client_timeout,
        )

    def _batched_documents(self, documents: List[Document]) -> List[Tuple[int, List[Document]]]:
        return [
            (start_index, documents[start_index:start_index + self.upload_batch_size])
            for start_index in range(0, len(documents), self.upload_batch_size)
        ]

    def _build_batch_ids(self, documents: List[Document], start_index: int) -> List[str]:
        ids = []
        for offset, doc in enumerate(documents):
            metadata = doc.metadata or {}
            source_document_id = (
                metadata.get("document_id")
                or metadata.get("id")
                or metadata.get("uuid")
                or metadata.get("file_unique_id")
            )
            chunk_marker = metadata.get("chunk_index", start_index + offset)
            if source_document_id is None:
                content_hash = hashlib.sha256(doc.page_content.encode("utf-8")).hexdigest()[:16]
                source_document_id = f"unknown:{content_hash}"
            stable_key = f"{self.collection_name}:{source_document_id}:{chunk_marker}"
            ids.append(str(uuid.uuid5(uuid.NAMESPACE_URL, stable_key)))
        return ids

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=2, max=12), reraise=True)
    def _upload_batch(
        self,
        batch_documents: List[Document],
        batch_ids: List[str],
        batch_number: int,
        total_batches: int,
    ):
        self.vector_store.add_documents(
            batch_documents,
            ids=batch_ids,
            batch_size=len(batch_documents),
            wait=False,
            timeout=self.upsert_timeout,
        )
        logger.info(
            "Uploaded batch %s/%s (%s docs)",
            batch_number,
            total_batches,
            len(batch_documents),
        )
    
    def get_client(self):
        return self.client
    
    def create_payload_indexes(self, payload : dict):

        """" 
        PLEASE MAKE A DICT AND IN THAT DICT THE DATA SHOULD BE IN THIS MANNER :
        PAYLOAD={"uuid": PayloadSchemaType.UUID,"int": PayloadSchemaType.INTEGER,.......}
        """

        logger.info("Creating payload indexes")
        try:

            for key,data_type in payload.items():

                self.client.create_payload_index(
                    collection_name=self.collection_name,
                    field_name=f"metadata.{key}",
                    field_schema=data_type
                )
        
        except Exception as e:
            logger.error(f"Failed to create payload indexes : {e}")
            raise

    def delete_all_payload_indexes(self):
        info = self.client.get_collection(self.collection_name)
        payload_indexes = info.payload_schema

        if not payload_indexes:
            print("No payload indexes found.")
            return

        for field in payload_indexes.keys():
            print(f"Deleting index: {field}")
            self.client.delete_payload_index(
                collection_name=self.collection_name,
                field_name=field
            )

        print("All payload indexes deleted.")

    def get_payload_indexes(self):
        logger.info("Fetching payload indexes")
        try:
            info = self.client.get_collection(self.collection_name)

            return info.payload_schema
        except Exception as e:
            logger.error(f"Failed to fetch payload indexes : {e}")
            raise


    def _ensure_collection(self):
        try:
            # More reliable than collection_exists(): try fetching collection info first.
            try:
                self.client.get_collection(self.collection_name)
                logger.info("Collection '%s' exists.", self.collection_name)
                return
            except UnexpectedResponse as e:
                # Qdrant returns 404 when the collection does not exist.
                if getattr(e, "status_code", None) != 404:
                    raise

            logger.info("Collection '%s' not found. Creating it...", self.collection_name)

            # -------- VECTORS CONFIG --------
            vectors_config = {
                "dense": VectorParams(
                    size=self.vector_size,
                    distance=Distance.COSINE,
                    on_disk=self.enable_on_disk,  # toggle
                )
            }

            # -------- SPARSE CONFIG --------
            sparse_config = {
                "sparse": SparseVectorParams(
                    index=SparseIndexParams(on_disk=self.enable_on_disk)
                )
            }

            # -------- HNSW --------
            hnsw_config = HnswConfigDiff(
                m=self.hnsw_m,
                ef_construct=self.hnsw_ef_construct,
            )

            # -------- OPTIONAL CONFIGS --------
            quantization_config = None
            if self.enable_quantization:
                quantization_config = ScalarQuantization(
                    scalar=ScalarQuantizationConfig(
                        type="int8",
                        quantile=self.quantile,
                        always_ram=self.quant_always_ram,
                    )
                )

            optimizers_config = None
            if self.enable_optimizers:
                optimizers_config = OptimizersConfigDiff(
                    indexing_threshold=10000,
                    memmap_threshold=10000,
                )

            # -------- CREATE COLLECTION --------
            logger.info(
                "Creating collection '%s' (on_disk_vectors=%s on_disk_payload=%s quant=%s quant_always_ram=%s retrieval_mode=%s)",
                self.collection_name,
                self.enable_on_disk,
                self.enable_on_disk_payload,
                self.enable_quantization,
                self.quant_always_ram,
                self.retrieval_mode,
            )
            self.client.create_collection(
                collection_name=self.collection_name,
                vectors_config=vectors_config,
                sparse_vectors_config=sparse_config,
                hnsw_config=hnsw_config,
                quantization_config=quantization_config,  # toggle
                optimizers_config=optimizers_config,      # toggle
                on_disk_payload=self.enable_on_disk_payload,  # toggle
            )

            # Verify creation
            self.client.get_collection(self.collection_name)
            logger.info("Collection '%s' created successfully.", self.collection_name)
        except UnexpectedResponse as e:
            logger.error(f"Qdrant API error while ensuring collection: {e}")
            raise

    def _init_langchain_store(self) -> QdrantVectorStore:
        embeddings = OpenAIEmbeddings(
            model=self.embedding_model,
            max_retries=3 # Built-in Langchain retries for OpenAI rate limits
        )

        # Only initialize sparse embeddings when needed (hybrid); this avoids extra overhead
        # when running dense-only retrieval for lower latency.
        use_hybrid = self.retrieval_mode == "HYBRID"
        sparse_embeddings = FastEmbedSparse(model_name="Qdrant/bm25") if use_hybrid else None

        retrieval_mode = RetrievalMode.HYBRID if use_hybrid else RetrievalMode.DENSE

        return QdrantVectorStore(
            client=self.client,
            collection_name=self.collection_name,
            embedding=embeddings,
            sparse_embedding=sparse_embeddings,
            retrieval_mode=retrieval_mode,
            vector_name="dense",
            sparse_vector_name="sparse",
        )

    # -------------------------
    # Public API
    # -------------------------
    def add_documents(self, documents: List[Document]):
        """
        Adds pre-built Document objects to the vector store.
        Assumes metadata is already included in each Document.
        """
        if not documents:
            logger.warning("add_documents called with empty documents list.")
            return

        try:
            total_documents = len(documents)
            batches = self._batched_documents(documents)
            total_batches = len(batches)

            logger.info(
                "Uploading %s documents to collection '%s' in %s batches (batch_size=%s, timeout=%ss)...",
                total_documents,
                self.collection_name,
                total_batches,
                self.upload_batch_size,
                self.upsert_timeout,
            )

            for batch_number, (start_index, batch_documents) in enumerate(batches, start=1):
                batch_ids = self._build_batch_ids(batch_documents, start_index)
                self._upload_batch(
                    batch_documents=batch_documents,
                    batch_ids=batch_ids,
                    batch_number=batch_number,
                    total_batches=total_batches,
                )

            logger.info("Documents added successfully.")
            return True
        except Exception as e:
            logger.error(f"Failed to add documents: {e}")
            raise

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=1, max=5))
    def similarity_search(self, query: str, k: int = 5) -> List[Document]:
        logger.debug(f"Executing similarity search for query: '{query}' (k={k})")
        try:
            return self.vector_store.similarity_search(query, k=k)
        except Exception as e:
            logger.error(f"Similarity search failed: {e}")
            raise

    def delete_collection(self):
        logger.warning(f"Deleting collection: {self.collection_name}")
        try:
            self.client.delete_collection(self.collection_name)
            logger.info("Collection deleted successfully.")
        except Exception as e:
            logger.error(f"Failed to delete collection: {e}")
            raise
    
    def delete_file(self,file_uuid : str):
        logger.warning(f"Deleting chunks from : {self.collection_name}")
        try :
            self.client.delete(
                collection_name=self.collection_name,
                points_selector=FilterSelector(
                    filter=(
                        Filter(
                            must=[
                                FieldCondition(
                                    key="metadata.document_id",
                                    match=MatchValue(value=file_uuid)
                                )
                            ]
                        )
                    )
                )

            )
            logger.info("Chunks deleted successfully.")
            return True
        
        except Exception as e :
            logger.error(f"Failed to delete points : {e} ")
            raise



    def health_check(self) -> bool:
        try:
            # collection_exists is a lighter network call than get_collections()
            self.client.collection_exists(self.collection_name)
            return True
        except Exception as e:
            logger.error(f"Health check failed: {e}")
            return False
