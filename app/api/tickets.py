from datetime import datetime, timezone
from uuid import uuid4
from fastapi import APIRouter, Depends, HTTPException, status
from typing import Any

from app.api.dependencies import get_session_store
from app.schemas.ticket import TicketCreateRequest
from app.services.auth_service import get_authenticated_user_id, verify_supabase_user
from app.services.authorization import require_app_actor
from app.services.rate_limit import enforce_rate_limit
from app.core.config import settings
from app.services.session_store import SessionStore

router = APIRouter()


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_ticket(
    payload: TicketCreateRequest,
    auth_user: dict[str, Any] = Depends(verify_supabase_user),
    session_store: SessionStore = Depends(get_session_store),
):
    actor = await require_app_actor(auth_user, roles={"student"})
    await enforce_rate_limit(
        get_authenticated_user_id(auth_user),
        action="ticket_create",
        limit=settings.ticket_rate_limit_per_user,
        window_seconds=settings.ticket_rate_limit_window_seconds,
    )
    if not payload.query.strip():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Query cannot be empty")
    session_id = str(payload.session_id).strip() if payload.session_id else None
    if session_id and not session_store.ensure_session_owner(
        session_id=session_id, owner_id=get_authenticated_user_id(auth_user),
        create_if_missing=False, claim_unowned=False,
    ):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Session is not accessible")
    return {
        "ticket_id": str(uuid4()),
        "query": payload.query.strip(),
        "status": "open",
        "answer": None,
        "user_id": actor.id,
        "session_id": session_id,
        "reason": payload.reason,
        "created_at": datetime.now(timezone.utc),
    }


@router.get("")
async def list_tickets(auth_user: dict[str, Any] = Depends(verify_supabase_user)):
    await require_app_actor(auth_user, roles={"admin", "registrar"})
    return []


@router.get("/{ticket_id}")
async def get_ticket(ticket_id: str, auth_user: dict[str, Any] = Depends(verify_supabase_user)):
    await require_app_actor(auth_user, roles={"admin", "registrar"})
    raise HTTPException(status.HTTP_404_NOT_FOUND, "Ticket not found")
