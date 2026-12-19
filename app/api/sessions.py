from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status

from app.api.dependencies import get_session_store
from app.schemas.session import CreateSessionRequest, CreateSessionResponse , HistoryResponse
from app.services.auth_service import (
    verify_supabase_user,
    get_authenticated_user_id,
)
from app.services.session_store import SessionStore 
from app.services.authorization import require_app_actor
from app.services.rate_limit import enforce_rate_limit
from app.core.config import settings


router = APIRouter()


@router.post(
    "",
    response_model=CreateSessionResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_session(
    payload: CreateSessionRequest | None = None,
    auth_user: dict[str, Any] = Depends(verify_supabase_user),
    session_store: SessionStore = Depends(get_session_store),
):
    user_id = get_authenticated_user_id(auth_user)
    await require_app_actor(auth_user)
    await enforce_rate_limit(
        user_id,
        action="session_create",
        limit=settings.session_rate_limit_per_user,
        window_seconds=settings.session_rate_limit_window_seconds,
    )

    try:
        session_id = session_store.create_session(owner_id=user_id)

    except PermissionError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        ) from exc

    return CreateSessionResponse(
        session_id=session_id,
        title=(payload.title if payload else None) or "New chat",
    )


@router.get("/{session_id}")
async def verify_session(
    session_id: str,
    auth_user: dict[str, Any] = Depends(verify_supabase_user),
    session_store: SessionStore = Depends(get_session_store),
):
    """Confirm a session was issued by this backend and belongs to the caller."""
    user_id = get_authenticated_user_id(auth_user)
    await require_app_actor(auth_user)
    normalized = (session_id or "").strip()

    if not normalized:
        raise HTTPException(status_code=400, detail="Session id is required")
    if not session_store.session_exists(normalized):
        raise HTTPException(status_code=404, detail="Session was not issued or has expired")
    if not session_store.ensure_session_owner(
        normalized,
        user_id,
        create_if_missing=False,
        claim_unowned=False,
    ):
        raise HTTPException(status_code=403, detail="Session is not accessible")

    return {"session_id": normalized}

@router.get("/{session_id}/history", response_model=HistoryResponse)
async def get_session_history(
    session_id: str,
    _auth_user: dict = Depends(verify_supabase_user),
    session_store: SessionStore = Depends(get_session_store),
):
    user_id = get_authenticated_user_id(_auth_user)
    await require_app_actor(_auth_user)
    normalized = (session_id or "").strip()
    if not normalized:
        raise HTTPException(status_code=400, detail="Session id is required")

    if not session_store.session_exists(normalized):
        return HistoryResponse(session_id=normalized, messages=[])

    has_access = session_store.ensure_session_owner(
        normalized,
        user_id,
        create_if_missing=False,
        claim_unowned=False,
    )
    if not has_access:
        raise HTTPException(status_code=403, detail="Session is not accessible")

    return HistoryResponse(session_id=normalized, messages=session_store.get_messages(normalized))
