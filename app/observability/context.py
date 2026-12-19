"""Fail-open request event collection with a single batched persistence call."""

from __future__ import annotations

import logging
import time
import uuid
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from app.core.config import settings

logger = logging.getLogger(__name__)
_CURRENT: ContextVar["ObservabilityContext | None"] = ContextVar("kchat_observability", default=None)


def bind_current(context: "ObservabilityContext") -> Token:
    return _CURRENT.set(context)


def current_context() -> "ObservabilityContext | None":
    return _CURRENT.get()


def unbind_current(token: Token) -> None:
    _CURRENT.reset(token)


class EventFactory:
    """Creates consistently shaped, content-safe event rows."""

    @staticmethod
    def create(context: "ObservabilityContext", name: str, *, status: str = "ok",
               duration_ms: float | None = None, **attrs: Any) -> dict[str, Any]:
        attributes = dict(attrs)
        row: dict[str, Any] = {
            "id": str(uuid.uuid4()),
            "parent_event_id": (
                context.external_parent_event_id if name == "api.chat.accepted"
                else context.root_event_id
            ),
            "trace_id": context.trace_id,
            "query_id": context.query_id,
            "auth_user_id": context.auth_user_id,
            "app_user_id": context.app_user_id,
            "conversation_id": context.conversation_id,
            "session_id": context.session_id,
            "event_name": name,
            "status": status,
            "occurred_at": datetime.now(timezone.utc).isoformat(),
            "duration_ms": max(0, round(duration_ms, 3)) if duration_ms is not None else None,
            # PostgREST bulk inserts require every row to have the same keys.
            # Keep nullable database columns present on every event.
            "provider": None,
            "model": None,
            "input_tokens": None,
            "output_tokens": None,
            "units": None,
            "unit_type": None,
            "cost_usd": None,
            "cost_status": None,
            "rate_card_version": None,
            "attributes": {},
        }
        row.update({key: attributes.pop(key) for key in list(attributes) if key in {
            "provider", "model", "input_tokens", "output_tokens", "units",
            "unit_type", "cost_usd", "cost_status", "rate_card_version"
        }})
        row["attributes"] = attributes
        return row


@dataclass
class ObservabilityContext:
    trace_id: str
    query_id: str
    auth_user_id: str | None
    app_user_id: str | None = None
    conversation_id: str | None = None
    session_id: str | None = None
    external_parent_event_id: str | None = None
    root_event_id: str | None = None
    _events: list[dict[str, Any]] = field(default_factory=list)

    def record(self, name: str, *, status: str = "ok", started: float | None = None,
               duration_ms: float | None = None, **attrs: Any) -> None:
        if started is not None:
            duration_ms = (time.perf_counter() - started) * 1000
        event = EventFactory.create(self, name, status=status,
                                    duration_ms=duration_ms, **attrs)
        self._events.append(event)
        if name == "api.chat.accepted" or (self.root_event_id is None and event["parent_event_id"] is None):
            self.root_event_id = event["id"]

    async def flush(self) -> None:
        if not self._events:
            return
        try:
            from app.documents.repository import SupabaseDocumentRepository

            await SupabaseDocumentRepository().request(
                "POST", "observability_events", payload=self._events,
                params={"on_conflict": "id"}, prefer="resolution=ignore-duplicates,return=minimal",
            )
            self._events.clear()
        except Exception as error:
            # Telemetry must never take down a user chat response.
            logger.error("Observability batch persistence failed (%s)", type(error).__name__)


class RecorderFactory:
    """Creates a request-local recorder to keep trace state isolated across workers."""

    @staticmethod
    def create(*, auth_user_id: str | None, trace_id: str | None = None,
               query_id: str | None = None, app_user_id: str | None = None,
               conversation_id: str | None = None, session_id: str | None = None,
               parent_event_id: str | None = None) -> ObservabilityContext:
        return ObservabilityContext(
            trace_id=trace_id or str(uuid.uuid4()), query_id=query_id or str(uuid.uuid4()),
            auth_user_id=auth_user_id, app_user_id=app_user_id,
            conversation_id=conversation_id, session_id=session_id,
            external_parent_event_id=parent_event_id,
        )

    @staticmethod
    async def resolve_owned_metadata(auth_user_id: str, requested_conversation_id: str | None,
                                     requested_parent_event_id: str | None = None,
                                     trace_id: str | None = None,
                                     query_id: str | None = None
                                     ) -> tuple[str | None, str | None, str | None]:
        """Resolve internal IDs from verified auth identity, never from browser claims."""
        try:
            from app.documents.repository import SupabaseDocumentRepository

            repository = SupabaseDocumentRepository()
            users, _ = await repository.request("GET", "users", params={
                "select": "id", "auth_id": f"eq.{auth_user_id}", "limit": "1",
            })
            app_user_id = users[0].get("id") if users else None
            conversation_id = None
            if app_user_id and requested_conversation_id:
                conversations, _ = await repository.request("GET", "conversations", params={
                    "select": "id", "id": f"eq.{requested_conversation_id}",
                    "user_id": f"eq.{app_user_id}", "limit": "1",
                })
                conversation_id = conversations[0].get("id") if conversations else None
            parent_event_id = None
            if requested_parent_event_id and trace_id and query_id:
                parents, _ = await repository.request("GET", "observability_events", params={
                    "select": "id", "id": f"eq.{requested_parent_event_id}",
                    "trace_id": f"eq.{trace_id}", "query_id": f"eq.{query_id}",
                    "auth_user_id": f"eq.{auth_user_id}",
                    "event_name": "eq.frontend.api.chat.accepted", "limit": "1",
                })
                parent_event_id = parents[0].get("id") if parents else None
            return app_user_id, conversation_id, parent_event_id
        except Exception as error:
            logger.warning("Observability ownership resolution failed (%s)", type(error).__name__)
            return None, None, None
