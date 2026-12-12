"""
Structured JSON logging.

TRD section 10.3 requires logs to carry a request ID, the internal user UUID,
tool, status, and duration, while never containing tokens, secrets, or note and
task content. The formatter only serialises an allowlist of structured fields
that callers attach with ``extra``; it never dumps arbitrary record attributes.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging

from src.mcp_server.config import settings
from src.mcp_server.observability.request_context import get_request_id
from src.mcp_server.shared.context import get_current_user

# Fields that may appear in a JSON log line. Nothing here can contain note or
# task content, request bodies, or credentials.
_STRUCTURED_FIELDS = (
    "tool",
    "status",
    "duration_ms",
    "method",
    "path",
    "http_status",
    "reason",
)


class JsonFormatter(logging.Formatter):
    """Serialise one log record as a compact, single-line JSON object."""

    def format(self, record: logging.LogRecord) -> str:
        user_id = getattr(record, "user_id", None)
        if user_id is None:
            current = get_current_user()
            user_id = current.id if current is not None else None

        payload: dict[str, object] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": getattr(record, "request_id", None) or get_request_id(),
            "user_id": user_id,
        }
        for field in _STRUCTURED_FIELDS:
            value = getattr(record, field, None)
            if value is not None:
                payload[field] = value

        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)

        return json.dumps(payload, default=str, ensure_ascii=False)


def configure_logging() -> None:
    """Attach one idempotent JSON handler to the root logger when enabled."""
    level = getattr(logging, settings.log_level.upper(), logging.INFO)
    root = logging.getLogger()
    root.setLevel(level)

    if not settings.log_json:
        return

    for handler in root.handlers:
        if getattr(handler, "_mcp_json_handler", False):
            return

    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    handler._mcp_json_handler = True  # type: ignore[attr-defined]
    root.addHandler(handler)
