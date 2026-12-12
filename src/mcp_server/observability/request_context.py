"""
Request-scoped correlation IDs.

Every request receives an ``X-Request-ID`` (configurable) which is available
through a context variable while the request runs. The JSON log formatter reads
the same variable, so tool logs and HTTP logs can be correlated without passing
the ID through every function.
"""

from __future__ import annotations

from contextvars import ContextVar
import uuid

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.mcp_server.config import settings

_request_id_ctx: ContextVar[str | None] = ContextVar("request_id", default=None)


def get_request_id() -> str | None:
    """Return the current request ID, if the request context set one."""
    return _request_id_ctx.get()


def set_request_id(value: str | None) -> object:
    """Set the request ID and return the context token for resetting it."""
    return _request_id_ctx.set(value)


def reset_request_id(token: object) -> None:
    """Restore the previous request ID context value."""
    _request_id_ctx.reset(token)  # type: ignore[arg-type]


def _normalise(value: str | None) -> str | None:
    """Keep a caller-supplied ID printable, safe to echo, and bounded."""
    if not value:
        return None
    cleaned = "".join(ch for ch in value if 32 <= ord(ch) < 127).strip()
    return cleaned[:128] or None


class RequestContextMiddleware:
    """Add a request ID to the ASGI scope, context, and response headers."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        header_name = settings.request_id_header
        supplied = _normalise(Headers(scope=scope).get(header_name))
        request_id = supplied or uuid.uuid4().hex

        if "state" not in scope:
            scope["state"] = {}
        scope["state"]["request_id"] = request_id

        token = set_request_id(request_id)

        async def send_with_request_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                encoded = header_name.encode("latin-1")
                if not any(key.lower() == encoded.lower() for key, _ in headers):
                    headers.append((encoded, request_id.encode("latin-1")))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            reset_request_id(token)
