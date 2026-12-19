import asyncio
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse

from app.schemas.chat import ChatRequest
from app.services.auth_service import (
    verify_supabase_user,
    get_authenticated_user_id,
)
from app.services.chat_stream_service import stream_chat_response
from app.services.session_store import SessionStore

from app.api.dependencies import get_session_store, get_semantic_cache
from app.cache.semantic_cache import SemanticCache
from app.observability import RecorderFactory
from app.services.authorization import require_app_actor
from app.services.rate_limit import enforce_rate_limit
from app.core.config import settings


router = APIRouter()


@router.post("")
async def chat_stream(
    request: Request,
    payload: ChatRequest,
    auth_user: dict[str, Any] = Depends(verify_supabase_user),
    session_store: SessionStore = Depends(get_session_store),
    semantic_cache: SemanticCache = Depends(get_semantic_cache),
):
    user_id = get_authenticated_user_id(auth_user)
    actor, _ = await asyncio.gather(
        require_app_actor(auth_user),
        enforce_rate_limit(user_id, action="chat", limit=settings.chat_rate_limit_per_user,
                           window_seconds=settings.chat_rate_limit_window_seconds),
    )
    if actor.role == "student" and (not actor.school_code or not actor.course_code):
        raise HTTPException(status.HTTP_409_CONFLICT, "Complete your student school and course before chatting")

    query = payload.query.strip()
    if not query:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Query cannot be empty",
        )

    has_access = session_store.ensure_session_owner(
        session_id=payload.session_id,
        owner_id=user_id,
        create_if_missing=False,
        claim_unowned=False,
    )

    if not has_access:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Session is not accessible",
        )

    # The verified actor supplies the internal user ID. Chat does not need to
    # re-query users, conversations, and event ancestry before cache lookup.
    # Unverified optional trace relationships are left unset.
    observability = RecorderFactory.create(
        auth_user_id=user_id,
        trace_id=str(payload.trace_id) if payload.trace_id else None,
        query_id=str(payload.query_id) if payload.query_id else None,
        app_user_id=actor.id,
        conversation_id=None,
        session_id=payload.session_id,
        parent_event_id=None,
    )
    observability.record("api.chat.accepted")
    request.state.observability_context = observability
    request.state.observability_trace_id = observability.trace_id
    request.state.observability_query_id = observability.query_id
    request.state.observability_session_id = observability.session_id

    return StreamingResponse(
        stream_chat_response(
            payload=payload,
            user_id=user_id,
            session_store=session_store,
            semantic_cache=semantic_cache,
            observability=observability,
            student_profile=actor if actor.role == "student" else None,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        },
    )
