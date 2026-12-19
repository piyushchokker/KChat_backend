import logging
import asyncio

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi import Response
from fastapi.responses import JSONResponse

from app.api.routes import router
from app.api.dependencies import get_session_store
from app.core.config import settings
from app.services.reranker_service import preload_reranker
from app.services.auth_service import close_jwks_cache
from app.documents.repository import close_repository_clients
from app.agents.prompts import get_agent_prompt_revision
from app.observability import ObservabilityMiddleware
from app.core.startup_checks import run_core_dependency_checks, run_startup_checks
from app.core.database_bootstrap import initialize_datastores
from app.documents.worker import run_document_worker
from app.documents.legacy_webhooks import run_semantic_cache_worker
from app.agents.cache_admission_worker import run_cache_admission_worker
from app.services.rate_limit import close_rate_limiter


_is_production = settings.app_env.strip().lower() in {"prod", "production"}
app = FastAPI(
    title="RAG Retrieval Backend",
    description="Backend for document upload, retrieval, chat, and fallback tickets.",
    version="1.0.0",
    docs_url=None if _is_production else "/docs",
    redoc_url=None if _is_production else "/redoc",
    openapi_url=None if _is_production else "/openapi.json",
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("uvicorn")


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return Response(status_code=204)

_cors_origins = [origin.strip().rstrip("/") for origin in settings.cors_origins.split(",") if origin.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
)
app.add_middleware(ObservabilityMiddleware)

app.include_router(router)


@app.get("/")
def root():
    return {
        "status": "ok",
        "message": "RAG Retrieval Backend is running",
    }


@app.get("/health/live")
def liveness_check():
    return {"status": "alive"}


@app.get("/health")
@app.get("/health/ready")
def health_check(request: Request):
    report = getattr(request.app.state, "startup_health", {"status": "starting"})
    status_code = 503 if report.get("status") == "degraded" else 200
    return JSONResponse(status_code=status_code, content=report)


@app.get("/health/deps")
async def dependency_health_check():
    # Preserve the old API. These probes check only infrastructure, not billable LLMs.
    return await run_core_dependency_checks()


@app.on_event("startup")
async def _startup_preload_models() -> None:
    # Provision schemas before health checks and workers can access the stores.
    # A failed initialization must stop startup in every environment so the
    # server never advertises readiness against an incomplete database.
    if settings.neo4j_enabled:
        from app.services.graph_rag_service import initialize_graph_store

        await initialize_graph_store()
    app.state.datastore_initialization = await initialize_datastores()
    await get_agent_prompt_revision()
    try:
        logger.info(
            "Startup: preload_models_on_startup=%s timeout=%ss",
            settings.preload_models_on_startup,
            settings.preload_models_timeout_seconds,
        )

        if not settings.preload_models_on_startup:
            logger.info("Startup: model preload disabled; skipping.")
        else:
            logger.info("Startup: preloading reranker...")
            ok = await preload_reranker(timeout_seconds=float(settings.preload_models_timeout_seconds))
            logger.info("Startup: reranker preload ok=%s", ok)

            if settings.preload_models_strict and not ok:
                raise RuntimeError("Startup failed: reranker preload did not complete successfully.")

        if settings.startup_health_checks:
            app.state.startup_health = await run_startup_checks()
            is_production = settings.app_env.strip().lower() in {"prod", "production"}
            if (settings.startup_health_strict or is_production) and app.state.startup_health["status"] != "healthy":
                raise RuntimeError("Startup dependency checks failed (STARTUP_HEALTH_STRICT=true).")
        else:
            logger.info("Startup dependency checks disabled (STARTUP_HEALTH_CHECKS=false).")
            app.state.startup_health = {"status": "unchecked", "healthy": 0, "total": 0, "services": {}}

        if settings.app_env.strip().lower() in {"prod", "production"}:
            # Chat session state must be shared across workers and survive restarts.
            get_session_store()

        if settings.document_worker_enabled and settings.redis_url:
            app.state.document_worker_stop = asyncio.Event()
            app.state.document_worker_task = asyncio.create_task(
                run_document_worker(app.state.document_worker_stop),
                name="document-ingestion-worker",
            )
        elif settings.document_worker_enabled:
            logger.error("Document ingestion worker not started: REDIS_URL is not configured")

        if settings.semantic_cache_worker_enabled and settings.redis_url:
            app.state.semantic_cache_worker_stop = asyncio.Event()
            app.state.semantic_cache_worker_task = asyncio.create_task(
                run_semantic_cache_worker(app.state.semantic_cache_worker_stop),
                name="cached-query-vectorization-worker",
            )
        elif settings.semantic_cache_worker_enabled:
            logger.error("Semantic cache worker not started: REDIS_URL is not configured")

        if settings.cache_admission_worker_enabled and settings.redis_url:
            app.state.cache_admission_worker_stop = asyncio.Event()
            app.state.cache_admission_worker_task = asyncio.create_task(
                run_cache_admission_worker(app.state.cache_admission_worker_stop),
                name="cache-admission-worker",
            )
        elif settings.cache_admission_worker_enabled:
            logger.error("Cache admission worker not started: REDIS_URL is not configured")
    except Exception:
        logger.exception("Startup: model preload failed unexpectedly.")
        if settings.preload_models_strict or settings.app_env.strip().lower() in {"prod", "production"}:
            raise


@app.on_event("shutdown")
async def _shutdown_document_worker() -> None:
    for name in ("document_worker", "semantic_cache_worker", "cache_admission_worker"):
        task = getattr(app.state, f"{name}_task", None)
        stop_event = getattr(app.state, f"{name}_stop", None)
        if task is None:
            continue
        if stop_event is not None:
            stop_event.set()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    await close_rate_limiter()
    await close_jwks_cache()
    await close_repository_clients()
    from app.services.graph_rag_service import close_graph_store

    await close_graph_store()
