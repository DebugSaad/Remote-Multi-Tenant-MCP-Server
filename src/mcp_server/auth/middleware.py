"""
Authentication Middleware for MCP Server (Phase 3).
Enforces Bearer authentication, JWT validation, and user identity resolution on protected endpoints (/mcp).
Returns 401 with WWW-Authenticate header containing resource_metadata and scope when unauthenticated.
Returns 403 when user is disabled (is_active = false).
Validates the token and resolves the user BEFORE any session can be created by the MCP SDK.
"""

import logging
from starlette.datastructures import Headers
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from src.mcp_server.auth.token_validator import TokenValidationError, TokenValidator
from src.mcp_server.auth.users import UserDisabledError, UserService
from src.mcp_server.config import settings
from src.mcp_server.shared.context import reset_current_user, set_current_user

logger = logging.getLogger(__name__)

PUBLIC_PATHS = frozenset({
    "/health",
    "/.well-known/oauth-protected-resource",
    "/.well-known/oauth-protected-resource/mcp",
})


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
    ):
        self.app = app
        self.token_validator = token_validator or TokenValidator()
        self.user_service = user_service or UserService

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

        # 5. Enforce max_request_bytes for streamed bodies and dispatch
        bytes_received = 0
        max_bytes = settings.max_request_bytes

        async def limited_receive():
            nonlocal bytes_received
            message = await receive()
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
