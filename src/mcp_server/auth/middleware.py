"""
Authentication Middleware for MCP Server (Phase 3).
Enforces Bearer authentication, JWT validation, and user identity resolution on protected endpoints (/mcp).
Returns 401 with WWW-Authenticate header containing resource_metadata and scope when unauthenticated.
Returns 403 when user is disabled (is_active = false).
Validates the token and resolves the user BEFORE any session can be created by the MCP SDK.
"""

import json
import logging
from typing import Any

from starlette.datastructures import Headers
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from src.mcp_server.audit.instrumentation import extract_tool_names
from src.mcp_server.audit.repository import AuditRepository
from src.mcp_server.auth.token_validator import TokenValidationError, TokenValidator
from src.mcp_server.auth.users import UserDisabledError, UserService
from src.mcp_server.config import settings
from src.mcp_server.observability.metrics import (
    record_auth_failure,
    record_rate_limited,
    record_request,
)
from src.mcp_server.rate_limit.limiter import (
    RateLimiterUnavailable,
    RedisRateLimiter,
)
from src.mcp_server.shared.context import reset_current_user, set_current_user

logger = logging.getLogger(__name__)

PUBLIC_PATHS = frozenset({
    "/health",
    "/metrics",
    "/.well-known/oauth-protected-resource",
    "/.well-known/oauth-protected-resource/mcp",
})

# Write tools consume more tokens than read tools. Keep this list in sync with
# the registered tool names.
WRITE_TOOLS = frozenset({
    "create_note",
    "delete_note",
    "add_task",
    "complete_task",
})


class _RequestBodyTooLarge(Exception):
    """Internal signal that a streamed request body exceeded the limit."""


def _json_rpc_cost(payload: Any, write_cost: int) -> tuple[int, bool]:
    """Return (token cost, includes_write) for one JSON-RPC payload or batch."""
    if isinstance(payload, list):
        costs = [_json_rpc_cost(item, write_cost) for item in payload]
        return sum(cost for cost, _ in costs), any(write for _, write in costs)

    if not isinstance(payload, dict):
        return 1, False

    if payload.get("method") != "tools/call":
        return 1, False

    params = payload.get("params")
    if not isinstance(params, dict):
        return 1, False

    tool_name = params.get("name")
    if tool_name in WRITE_TOOLS:
        return write_cost, True
    return 1, False


def _request_cost(body: bytes, write_cost: int) -> tuple[int, bool]:
    """Parse a request body and return its rate-limit cost."""
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        # Malformed JSON is handled by the MCP layer. Charge the base cost so
        # it cannot be used to bypass the limiter.
        return 1, False
    return _json_rpc_cost(payload, write_cost)


async def _read_request_body(receive: Receive, max_bytes: int) -> bytes:
    """Buffer a request body while enforcing the configured size limit."""
    chunks: list[bytes] = []
    total = 0
    while True:
        message = await receive()
        if message.get("type") == "http.disconnect":
            break
        if message.get("type") != "http.request":
            continue

        chunk = message.get("body", b"")
        total += len(chunk)
        if total > max_bytes:
            raise _RequestBodyTooLarge
        chunks.append(chunk)
        if not message.get("more_body", False):
            break
    return b"".join(chunks)


def _replay_receive(body: bytes, receive: Receive) -> Receive:
    """
    Return a receive callable that replays a buffered request body once.

    After the body is replayed, delegate to the original receive so the MCP
    transport still observes a real client disconnect rather than a synthetic
    one, which would cancel in-flight tool execution.
    """
    delivered = False

    async def replay() -> dict[str, Any]:
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await receive()

    return replay


class AuthMiddleware:
    """
    ASGI Middleware checking and validating Bearer tokens on protected routes.
    Executes before the MCP SDK route handlers to block unauthenticated callers
    from opening sessions.
    """

    def __init__(
        self,
        app: ASGIApp,
        token_validator: TokenValidator | None = None,
        user_service: type[UserService] | UserService | None = None,
        rate_limiter: RedisRateLimiter | None = None,
    ):
        self.app = app
        self.token_validator = token_validator or TokenValidator()
        self.user_service = user_service or UserService
        self.rate_limiter = rate_limiter or RedisRateLimiter(
            settings.redis_url,
            burst=settings.rate_limit_burst,
            per_minute=settings.rate_limit_per_minute,
            write_cost=settings.rate_limit_write_cost,
            key_ttl_seconds=settings.rate_limit_key_ttl_seconds,
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        method = scope.get("method", "GET")

        # Allow CORS preflight and exact public endpoints without authentication
        if method == "OPTIONS" or path in PUBLIC_PATHS:
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        content_length = headers.get("content-length")
        if content_length:
            try:
                if int(content_length) > settings.max_request_bytes:
                    response = JSONResponse(
                        {"error": "payload_too_large", "error_description": "Request body exceeds size limit"},
                        status_code=413,
                    )
                    await response(scope, receive, send)
                    return
            except ValueError:
                pass

        auth_header = headers.get("authorization")

        # 1. Check for missing or malformed Authorization header
        if not auth_header or not auth_header.strip().lower().startswith("bearer "):
            record_auth_failure("missing_token")
            metadata_url = f"{settings.mcp_resource_url.rstrip('/')}/.well-known/oauth-protected-resource/mcp"
            www_auth = f'Bearer resource_metadata="{metadata_url}", scope="{settings.mcp_scope}"'

            response = JSONResponse(
                {
                    "error": "unauthorized",
                    "error_description": "Authentication required. Bearer token missing.",
                },
                status_code=401,
                headers={
                    "WWW-Authenticate": www_auth,
                    "Access-Control-Allow-Origin": "*",
                    "Access-Control-Expose-Headers": "WWW-Authenticate, Mcp-Session-Id",
                },
            )
            await response(scope, receive, send)
            return

        raw_token = auth_header.strip().split(" ", 1)[1].strip()

        # 2. Validate token claims, signature, expiration, issuer, audience
        try:
            claims = self.token_validator.validate_token(raw_token)
        except TokenValidationError as exc:
            record_auth_failure("invalid_token")
            metadata_url = f"{settings.mcp_resource_url.rstrip('/')}/.well-known/oauth-protected-resource/mcp"
            www_auth = (
                f'Bearer resource_metadata="{metadata_url}", '
                f'scope="{settings.mcp_scope}", '
                f'error="{exc.error_code}", '
                f'error_description="{exc.message}"'
            )
            response = JSONResponse(
                {
                    "error": exc.error_code,
                    "error_description": exc.message,
                },
                status_code=401,
                headers={
                    "WWW-Authenticate": www_auth,
                    "Access-Control-Allow-Origin": "*",
                    "Access-Control-Expose-Headers": "WWW-Authenticate, Mcp-Session-Id",
                },
            )
            await response(scope, receive, send)
            return
        except Exception:
            record_auth_failure("invalid_token")
            logger.exception("Unexpected error during token verification")
            metadata_url = f"{settings.mcp_resource_url.rstrip('/')}/.well-known/oauth-protected-resource/mcp"
            www_auth = (
                f'Bearer resource_metadata="{metadata_url}", '
                f'scope="{settings.mcp_scope}", '
                f'error="invalid_token", '
                f'error_description="Token verification failed"'
            )
            response = JSONResponse(
                {
                    "error": "invalid_token",
                    "error_description": "Token verification failed",
                },
                status_code=401,
                headers={
                    "WWW-Authenticate": www_auth,
                    "Access-Control-Allow-Origin": "*",
                    "Access-Control-Expose-Headers": "WWW-Authenticate, Mcp-Session-Id",
                },
            )
            await response(scope, receive, send)
            return

        # 3. Resolve user identity and upsert users row from token's sub
        try:
            user = await self.user_service.get_or_create_user(claims)
        except UserDisabledError as exc:
            record_auth_failure("disabled_user")
            response = JSONResponse(
                {
                    "error": "forbidden",
                    "error_description": "Access denied",
                },
                status_code=403,
                headers={
                    "Access-Control-Allow-Origin": "*",
                    "Access-Control-Expose-Headers": "Mcp-Session-Id",
                },
            )
            await response(scope, receive, send)
            return
        except Exception as exc:
            record_auth_failure("identity_error")
            response = JSONResponse(
                {
                    "error": "server_error",
                    "error_description": "Failed to resolve user identity",
                },
                status_code=500,
                headers={"Access-Control-Allow-Origin": "*"},
            )
            await response(scope, receive, send)
            return

        # 4. Context & request state propagation with internal user_id
        ctx_tokens = set_current_user(user)
        if "state" not in scope:
            scope["state"] = {}
        scope["state"]["user"] = user
        scope["state"]["user_id"] = user.id

        # 5. Buffer the body when the rate-limit cost depends on the tool name,
        #    then enforce the per-user token bucket before MCP dispatch.
        max_bytes = settings.max_request_bytes
        app_receive: Receive = receive

        if path == "/mcp" and method == "POST":
            try:
                request_body = await _read_request_body(receive, max_bytes)
            except _RequestBodyTooLarge:
                response = JSONResponse(
                    {"error": "payload_too_large", "error_description": "Request body exceeds size limit"},
                    status_code=413,
                )
                await response(scope, receive, send)
                reset_current_user(ctx_tokens)
                return
            cost, includes_write = _request_cost(
                request_body,
                self.rate_limiter.write_cost,
            )
            try:
                scope["state"]["jsonrpc_payload"] = json.loads(request_body)
            except (ValueError, UnicodeDecodeError):
                scope["state"]["jsonrpc_payload"] = None
            app_receive = _replay_receive(request_body, receive)
        else:
            cost, includes_write = 1, False

        if path == "/mcp":
            try:
                decision = await self.rate_limiter.check(user.id, cost=cost)
            except RateLimiterUnavailable:
                if includes_write or not settings.rate_limit_fail_open_reads:
                    logger.error(
                        "Rate limiter unavailable; rejecting %s request for user %s",
                        "write" if includes_write else "read",
                        user.id,
                    )
                    response = JSONResponse(
                        {
                            "error": "rate_limiter_unavailable",
                            "error_description": "Rate limiter unavailable. Retry shortly.",
                        },
                        status_code=503,
                        headers={
                            "Retry-After": "1",
                            "Access-Control-Allow-Origin": "*",
                            "Access-Control-Expose-Headers": "Retry-After, Mcp-Session-Id",
                        },
                    )
                    await response(scope, receive, send)
                    reset_current_user(ctx_tokens)
                    return

                # Documented read policy: fail open when Redis is unavailable so
                # a cache outage does not stop non-mutating tools.
                logger.warning(
                    "Rate limiter unavailable; allowing read request for user %s",
                    user.id,
                )
            else:
                if not decision.allowed:
                    retry_after = max(1, decision.retry_after_seconds)
                    payload = scope.get("state", {}).get("jsonrpc_payload")
                    tool_names = extract_tool_names(payload)
                    record_rate_limited()
                    for tool_name in tool_names:
                        record_request(tool_name, "rate_limited")
                    if tool_names:
                        try:
                            await AuditRepository.record_many(
                                user.id,
                                tool_names,
                                "rate_limited",
                                duration_ms=0,
                            )
                        except Exception:
                            logger.warning(
                                "Could not write rate-limit audit rows",
                                exc_info=True,
                            )
                    response = JSONResponse(
                        {
                            "error": "rate_limited",
                            "error_description": (
                                f"Rate limit exceeded. Retry after {retry_after} seconds."
                            ),
                            "retry_after": retry_after,
                        },
                        status_code=429,
                        headers={
                            "Retry-After": str(retry_after),
                            "Access-Control-Allow-Origin": "*",
                            "Access-Control-Expose-Headers": "Retry-After, Mcp-Session-Id",
                            "X-RateLimit-Remaining": str(decision.remaining),
                        },
                    )
                    await response(scope, receive, send)
                    reset_current_user(ctx_tokens)
                    return

        # 6. Enforce max_request_bytes for streamed bodies and dispatch.
        bytes_received = 0

        async def limited_receive():
            nonlocal bytes_received
            message = await app_receive()
            if message.get("type") == "http.request":
                bytes_received += len(message.get("body", b""))
                if bytes_received > max_bytes:
                    raise ValueError("Request body exceeds size limit")
            return message

        try:
            await self.app(scope, limited_receive, send)
        except ValueError as exc:
            if "exceeds size limit" in str(exc):
                response = JSONResponse(
                    {"error": "payload_too_large", "error_description": "Request body exceeds size limit"},
                    status_code=413,
                )
                await response(scope, receive, send)
            else:
                raise
        finally:
            reset_current_user(ctx_tokens)
