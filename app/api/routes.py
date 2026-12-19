from fastapi import APIRouter

from app.api.chat import router as chat_router
from app.api.sessions import router as sessions_router
from app.api.tickets import router as tickets_router
from app.api.evals import router as evals_router
from app.documents.api import router as documents_router
from app.documents.legacy_webhooks import router as document_webhooks_router
from app.agents.api import router as agent_prompts_router


router = APIRouter()

router.include_router(
    chat_router,
    prefix="/chat",
    tags=["Chat"],
)

router.include_router(
    sessions_router,
    prefix="/session",
    tags=["Session"],
)

router.include_router(
    tickets_router,
    prefix="/tickets",
    tags=["Tickets"],
)

router.include_router(
    evals_router,
    prefix="/evals",
    tags=["Evals"],
)

router.include_router(documents_router, prefix="/api", tags=["Documents"])
router.include_router(document_webhooks_router, tags=["Document webhooks"])
router.include_router(agent_prompts_router, prefix="/api", tags=["Agent prompts"])
