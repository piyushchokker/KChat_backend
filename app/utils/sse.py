import json
from typing import Any


def sse_event(event: str, data: dict[str, Any]) -> str:
    """
    Format data as a Server-Sent Event.

    SSE format:
    event: event_name
    data: json_data

    There must be a blank line after each event.
    """

    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"