from functools import cache, lru_cache
from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from typing import Literal


class Settings(BaseSettings):
    # App
    app_name: str = "RAG Retrieval Backend"
    app_env: str = "development"
    debug: bool = False
    cors_origins: str = "http://localhost:3000"

    # OpenAI
    openai_api_key: str | None = None
    embedding_model: str | None = None
    openai_llm_model: str | None = None

    # Jev typed routing decisions (optional; OpenAI router is the fallback).
    jev_provider: Literal["openrouter", "typesafe"] = "openrouter"
    openrouter_api_key: str | None = None
    openrouter_base_url: str = "https://openrouter.ai/api"
    typesafe_api_key: str | None = None
    # Leave unset to let the selected provider choose its canonical model ID.
    jev_model: str | None = None
    jev_confidence_threshold: float = Field(default=0.75, ge=0.0, le=1.0)

    # Embedding Model
    embedding_vector_size: int = 3072

    # LLM Config
    llm_temperature: float | None = None
    llm_timeout: int | None = None
    llm_max_retries: int | None = None
    llm_max_tokens: int | None = None


    # Qdrant
    qdrant_url: str | None = None
    qdrant_api_key: str | None = None
    qdrant_collection_name: str | None = Field(default=None, validation_alias=AliasChoices("QDRANT_COLLECTION_NAME"))
    qdrant_cache_collection_name: str = "my-cache-collection"
    retrieval_top_k: int = 5

    # Optional Neo4j GraphRAG store. Qdrant remains the chunk/vector fallback and cache store.
    neo4j_enabled: bool = False
    neo4j_uri: str | None = None
    neo4j_username: str = "neo4j"
    neo4j_password: str | None = None
    neo4j_database: str = "neo4j"
    neo4j_chunk_vector_index: str = "kchat_chunk_embedding"
    neo4j_candidate_k: int = Field(default=20, ge=1, le=100)
    neo4j_graph_hops: int = Field(default=2, ge=1, le=3)
    neo4j_expansion_score_threshold: float = Field(
        default=0.55,
        ge=0.0,
        le=1.0,
        validation_alias=AliasChoices("NEO4J_EXPANSION_SCORE_THRESHOLD"),
    )
    neo4j_retrieval_max_rounds: int = Field(
        default=3,
        ge=1,
        le=3,
        validation_alias=AliasChoices("NEO4J_RETRIEVAL_MAX_ROUNDS"),
    )

    # Retrieval
    # - dense: dense-only vector search
    # - hybrid: dense + sparse (BM25-style) fusion via Qdrant Query API
    retrieval_mode: Literal["dense", "hybrid"] = Field(
        default="dense",
        validation_alias=AliasChoices("RETRIEVAL_MODE"),
    )
    qdrant_dense_vector_name: str = Field(
        default="dense",
        validation_alias=AliasChoices("QDRANT_DENSE_VECTOR_NAME"),
    )
    qdrant_sparse_vector_name: str = Field(
        default="sparse",
        validation_alias=AliasChoices("QDRANT_SPARSE_VECTOR_NAME"),
    )
    retrieval_hybrid_fusion: Literal["rrf"] = Field(
        default="rrf",
        validation_alias=AliasChoices("RETRIEVAL_HYBRID_FUSION"),
    )
    retrieval_hybrid_prefetch_k: int | None = Field(
        default=None,
        validation_alias=AliasChoices("RETRIEVAL_HYBRID_PREFETCH_K"),
    )

    # Semantic Cache
    semantic_cache_enabled: bool = True
    semantic_cache_similarity_threshold: float = 0.88
    semantic_cache_top_k: int = 1
    semantic_cache_ttl_seconds: int | None = None

    # Redis
    redis_url: str | None = None
    document_queue_name: str = Field(default="file_queue", validation_alias=AliasChoices("DOCUMENT_QUEUE_NAME", "REDIS_QUEUE_NAME"))
    semantic_cache_queue_name: str = "semantic_cache_queue"
    cache_admission_queue_name: str = "cache_admission_queue"

    # Supabase
    supabase_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices("SUPABASE_URL", "NEXT_PUBLIC_SUPABASE_URL"),
    )
    supabase_key: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "SUPABASE_KEY", "SUPABASE_SECRET_KEY", "SUPABASE_SERVICE_ROLE_KEY"
        ),
    )
    supabase_anon_key: str | None = None
    next_public_supabase_url: str | None = None
    next_public_supabase_anon_key: str | None = None
    supabase_jwt_audience: str = "authenticated"
    supabase_db_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices("SUPABASE_DB_URL"),
    )
    app_database_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices("APP_DATABASE_URL", "DATABASE_URL"),
    )
    postgres_admin_url: str | None = Field(default=None, validation_alias=AliasChoices("POSTGRES_ADMIN_URL"))
    database_provider: Literal["auto", "supabase", "postgres"] = "auto"
    database_name: str = "kchat"
    auto_migrate_supabase: bool = True
    auto_initialize_datastores: bool = True
    auth_cache_ttl_seconds: int = 60
    auth_cache_max_size: int = 10000

    # Session
    session_ttl_seconds: int = 24 * 60 * 60
    chat_rate_limit_per_user: int = Field(default=30, ge=1, le=1000)
    chat_rate_limit_window_seconds: int = Field(default=60, ge=1, le=3600)
    session_rate_limit_per_user: int = Field(default=12, ge=1, le=1000)
    session_rate_limit_window_seconds: int = Field(default=60, ge=1, le=3600)
    document_upload_rate_limit_per_user: int = Field(default=20, ge=1, le=1000)
    document_upload_rate_limit_window_seconds: int = Field(default=3600, ge=1, le=86400)
    ticket_rate_limit_per_user: int = Field(default=10, ge=1, le=1000)
    ticket_rate_limit_window_seconds: int = Field(default=3600, ge=1, le=86400)
    eval_rate_limit_per_admin: int = Field(default=5, ge=1, le=100)
    eval_rate_limit_window_seconds: int = Field(default=60, ge=1, le=3600)

    # Reranker
    reranker_model_name: str = "BAAI/bge-reranker-base"
    # reranker_top_k: int = 5
    retrieval_candidate_k: int = 25
    reranker_init_timeout_seconds: int = 300
    preload_models_on_startup: bool = False
    preload_models_timeout_seconds: int = 300
    preload_models_strict: bool = True
    startup_health_checks: bool = True
    startup_health_strict: bool = False
    document_worker_enabled: bool = True
    document_worker_max_retries: int = 5
    semantic_cache_worker_enabled: bool = True
    cache_admission_worker_enabled: bool = True

    voyage_api_key: str = ""
    voyage_rerank_model: str = "rerank-2.5-lite"
    unstructured_api_key: str = ""
    unstructured_api_url: str = "https://transform.unstructured.io"

    reranker_enabled: bool = True
    reranker_top_k: int = 6
    reranker_timeout_seconds: float = 12
    reranker_max_candidates: int = 40

    # Ragas
    ragas_max_workers: int | None = None


    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
