import logging
from functools import lru_cache
from app.cache.semantic_cache import SemanticCache
from app.core.config import settings

from app.services.session_store import SessionStore

logger = logging.getLogger(__name__)


@lru_cache
def get_session_store() -> SessionStore:
    store = SessionStore()
    if store.redis_client:
        logger.info("SessionStore: connected to Redis")
    else:
        logger.warning("SessionStore: Redis not configured or unreachable")
        if settings.app_env.strip().lower() in {"prod", "production"}:
            raise RuntimeError(
                "Redis is required in production to keep chat sessions consistent across backend instances"
            )
    return store





@lru_cache
def get_semantic_cache() -> SemanticCache:
    return SemanticCache()
