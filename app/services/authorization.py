"""Application authorization built on verified Supabase identities."""

from __future__ import annotations

from typing import Any, Iterable

from fastapi import HTTPException, status

from app.documents.repository import DocumentActor, DocumentRepositoryError, SupabaseDocumentRepository
from app.services.auth_service import get_authenticated_user_id

APP_ROLES = frozenset({"student", "registrar", "admin"})


async def require_app_actor(
    auth_user: dict[str, Any], *,
    roles: Iterable[str] | None = None,
    repository: SupabaseDocumentRepository | None = None,
) -> DocumentActor:
    """Require an active application account, optionally limited to specific roles."""
    try:
        actor = await (repository or SupabaseDocumentRepository()).current_actor(
            get_authenticated_user_id(auth_user)
        )
    except DocumentRepositoryError as error:
        if error.status_code == status.HTTP_404_NOT_FOUND:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Application access is not enabled") from error
        raise HTTPException(error.status_code, "Unable to verify application access") from error

    if not actor.is_allowed or actor.role not in APP_ROLES:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Application access is not enabled")

    allowed_roles = set(roles) if roles is not None else None
    if allowed_roles is not None and actor.role not in allowed_roles:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Forbidden")
    return actor
