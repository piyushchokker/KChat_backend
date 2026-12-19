"""ASGI request instrumentation for backend HTTP endpoints."""

from __future__ import annotations

import time
import uuid
from typing import Any

from app.observability.context import RecorderFactory, bind_current, unbind_current


class ObservabilityMiddleware:
    """Record one completed request event; detailed chat spans share its trace."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if path in {"/", "/health", "/favicon.ico"}:
            await self.app(scope, receive, send)
            return

        state = scope.setdefault("state", {})
        headers = {key.lower(): value for key, value in scope.get("headers", [])}
        supplied_trace = headers.get(b"x-trace-id", b"").decode("ascii", errors="ignore")
        try:
            trace_id = str(uuid.UUID(supplied_trace)) if supplied_trace else str(uuid.uuid4())
        except ValueError:
            trace_id = str(uuid.uuid4())

        recorder = RecorderFactory.create(auth_user_id=None, trace_id=trace_id)
        recorder.record("api.request.started", method=str(scope.get("method", "UNKNOWN")))
        state["observability_context"] = recorder
        state["observability_trace_id"] = trace_id
        context_token = bind_current(recorder)

        started = time.perf_counter()
        status_code = 500
        completed = False

        async def persist_request_event() -> None:
            nonlocal completed
            if completed:
                return
            recorder = state["observability_context"]
            route = scope.get("route")
            route_template = getattr(route, "path", None)
            recorder.record(
                "api.request",
                status="error" if status_code >= 400 else "ok",
                duration_ms=(time.perf_counter() - started) * 1000,
                method=str(scope.get("method", "UNKNOWN")),
                route=route_template,
                status_code=status_code,
            )
            await recorder.flush()
            completed = True

        async def observed_send(message: dict[str, Any]) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message.get("status", 500))
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                await persist_request_event()

        try:
            await self.app(scope, receive, observed_send)
        except Exception:
            await persist_request_event()
            raise
        finally:
            # Handles disconnects and unusual ASGI responses without recording twice.
            try:
                await persist_request_event()
            finally:
                unbind_current(context_token)
