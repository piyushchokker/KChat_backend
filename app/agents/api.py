"""Admin-only CRUD for the fixed set of runtime agent prompts."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from app.agents.prompts import PROMPT_SPECS, agent_prompt_catalog, refresh_agent_prompt_cache, validate_prompt
from app.documents.repository import DocumentActor, DocumentRepositoryError, SupabaseDocumentRepository
from app.services.auth_service import get_authenticated_user_id, verify_supabase_user

logger = logging.getLogger(__name__)
router = APIRouter()


def _repository() -> SupabaseDocumentRepository:
    return SupabaseDocumentRepository()


async def _admin(auth: dict[str, Any], repository: SupabaseDocumentRepository) -> DocumentActor:
    try:
        actor = await repository.current_actor(get_authenticated_user_id(auth))
    except DocumentRepositoryError as error:
        raise HTTPException(error.status_code, str(error)) from error
    if not actor.is_allowed or actor.role != "admin":
        raise HTTPException(403, "Forbidden")
    return actor


def _raise_repo(error: DocumentRepositoryError) -> None:
    logger.warning("Agent prompt persistence failed status=%s", error.status_code)
    if error.status_code == 400:
        raise HTTPException(503, "Agent prompt storage is unavailable; apply the agent prompts migration") from error
    raise HTTPException(error.status_code, str(error)) from error


class AgentPromptUpdate(BaseModel):
    prompt: str


@router.get("/admin/agent-prompts")
async def list_agent_prompts(
    response: Response,
    auth: dict[str, Any] = Depends(verify_supabase_user),
    repository: SupabaseDocumentRepository = Depends(_repository),
):
    await _admin(auth, repository)
    response.headers["Cache-Control"] = "no-store"
    try:
        rows, _ = await repository.request("GET", "agent_prompts", params={
            "select": "id,prompt", "id": "in.(" + ",".join(PROMPT_SPECS) + ")",
        })
        return {"agents": agent_prompt_catalog(rows)}
    except DocumentRepositoryError as error:
        _raise_repo(error)


@router.put("/admin/agent-prompts/{agent_id}")
async def update_agent_prompt(
    agent_id: str,
    request: Request,
    response: Response,
    auth: dict[str, Any] = Depends(verify_supabase_user),
    repository: SupabaseDocumentRepository = Depends(_repository),
):
    actor = await _admin(auth, repository)
    if agent_id not in PROMPT_SPECS:
        raise HTTPException(404, "Unknown agent prompt")
    try:
        body = AgentPromptUpdate.model_validate(await request.json())
        prompt = validate_prompt(agent_id, body.prompt)
    except Exception as error:
        raise HTTPException(400, "Invalid agent prompt") from error
    try:
        rows, _ = await repository.request("PATCH", "agent_prompts",
            params={"id": f"eq.{agent_id}"}, payload={"prompt": prompt},
            prefer="return=representation")
        if not rows:
            raise HTTPException(503, "Agent prompt table is not initialized; apply the backend migration")
        try:
            await repository.request("POST", "audit_logs", payload={
                "user_id": actor.id,
                "action": "agent_prompt_updated",
                "entity_type": "agent_prompt",
                "entity_id": agent_id,
                "metadata": {"agent_id": agent_id, "version": 1},
            }, prefer="return=minimal")
        except DocumentRepositoryError as error:
            # The prompt is already saved; audit failure must not make the client
            # retry a successful mutation. Never log the prompt text.
            logger.error("Agent prompt audit persistence failed agent_id=%s (%s)",
                         agent_id, type(error).__name__)
        await refresh_agent_prompt_cache()
        all_rows, _ = await repository.request("GET", "agent_prompts", params={
            "select": "id,prompt", "id": "in.(" + ",".join(PROMPT_SPECS) + ")",
        })
        response.headers["Cache-Control"] = "no-store"
        return {"agents": agent_prompt_catalog(all_rows)}
    except HTTPException:
        raise
    except DocumentRepositoryError as error:
        _raise_repo(error)
