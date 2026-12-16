"""
Admin HTTP endpoints.

These routes are mounted on the MCP Starlette app behind ``AuthMiddleware``.
Every route re-checks the resolved database role before touching the admin
pool, so a valid non-admin token receives a generic 403 and never opens the
``app_admin`` connection.
"""

from __future__ import annotations

import logging
from uuid import UUID

from mcp.server import MCPServer
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from src.mcp_server.admin.service import (
    AdminConflict,
    AdminDependencyUnavailable,
    AdminNotFound,
    AdminService,
)
from src.mcp_server.shared.context import get_current_user

logger = logging.getLogger(__name__)


class _BadRequest(ValueError):
    """Invalid query or path parameter."""


def _service(request: Request) -> AdminService | None:
    return getattr(request.app.state, "admin_service", None)


def _admin_denied(request: Request) -> Response | None:
    user = getattr(request.state, "user", None) or get_current_user()
    if user is None or user.role != "admin":
        return JSONResponse(
            {"error": "forbidden", "error_description": "Access denied"},
            status_code=403,
            headers={"Access-Control-Allow-Origin": "*"},
        )
    return None


def _error(exc: Exception) -> JSONResponse:
    if isinstance(exc, _BadRequest):
        return JSONResponse(
            {"error": "invalid_request", "error_description": str(exc)},
            status_code=400,
        )
    if isinstance(exc, AdminNotFound):
        return JSONResponse(
            {"error": "not_found", "error_description": "Not found"},
            status_code=404,
        )
    if isinstance(exc, AdminConflict):
        return JSONResponse(
            {"error": "conflict", "error_description": str(exc)},
            status_code=409,
        )
    if isinstance(exc, AdminDependencyUnavailable):
        return JSONResponse(
            {
                "error": "admin_unavailable",
                "error_description": "Admin operation unavailable. Retry shortly.",
            },
            status_code=503,
        )
    logger.exception("Unexpected admin endpoint failure")
    return JSONResponse(
        {"error": "server_error", "error_description": "Admin operation failed"},
        status_code=500,
    )


def _int_param(
    request: Request,
    name: str,
    *,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    raw = request.query_params.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise _BadRequest(f"{name} must be an integer") from exc
    if value < minimum or value > maximum:
        raise _BadRequest(f"{name} must be between {minimum} and {maximum}")
    return value


def _text_param(request: Request, name: str, *, maximum: int = 100) -> str | None:
    raw = request.query_params.get(name)
    if raw is None or raw == "":
        return None
    if len(raw) > maximum:
        raise _BadRequest(f"{name} must be at most {maximum} characters")
    return raw


def _path_uuid(value: str) -> str:
    try:
        return str(UUID(value))
    except (ValueError, AttributeError, TypeError) as exc:
        raise _BadRequest("user_id must be a valid UUID") from exc


def _actor_id(request: Request) -> str:
    user = getattr(request.state, "user", None) or get_current_user()
    if user is None:
        raise AdminDependencyUnavailable("Authenticated admin context is missing")
    return user.id


def register_admin_routes(server: MCPServer) -> None:
    """Register all Phase 8 admin routes with the MCP server."""

    @server.custom_route("/admin/users", methods=["GET"])
    async def admin_users(request: Request) -> Response:
        denied = _admin_denied(request)
        if denied is not None:
            return denied
        service = _service(request)
        if service is None:
            return _error(AdminDependencyUnavailable("Admin service is not configured"))
        try:
            limit = _int_param(request, "limit", default=20, minimum=1, maximum=100)
            offset = _int_param(request, "offset", default=0, minimum=0, maximum=1_000_000)
            search = _text_param(request, "search", maximum=100)
            users, total = await service.list_users(limit=limit, offset=offset, search=search)
        except Exception as exc:
            return _error(exc)
        return JSONResponse(
            {"users": users, "total": total, "limit": limit, "offset": offset}
        )

    @server.custom_route("/admin/users/{user_id}", methods=["GET"])
    async def admin_user(request: Request) -> Response:
        denied = _admin_denied(request)
        if denied is not None:
            return denied
        service = _service(request)
        if service is None:
            return _error(AdminDependencyUnavailable("Admin service is not configured"))
        try:
            user = await service.get_user(_path_uuid(request.path_params["user_id"]))
        except Exception as exc:
            return _error(exc)
        return JSONResponse({"user": user})

    @server.custom_route("/admin/users/{user_id}/activity", methods=["GET"])
    async def admin_user_activity(request: Request) -> Response:
        denied = _admin_denied(request)
        if denied is not None:
            return denied
        service = _service(request)
        if service is None:
            return _error(AdminDependencyUnavailable("Admin service is not configured"))
        try:
            user_id = _path_uuid(request.path_params["user_id"])
            limit = _int_param(request, "limit", default=50, minimum=1, maximum=200)
            offset = _int_param(request, "offset", default=0, minimum=0, maximum=1_000_000)
            user, rows, total = await service.get_user_activity(
                user_id, limit=limit, offset=offset
            )
        except Exception as exc:
            return _error(exc)
        return JSONResponse(
            {
                "user": user,
                "activity": rows,
                "total": total,
                "limit": limit,
                "offset": offset,
            }
        )

    @server.custom_route("/admin/audit", methods=["GET"])
    async def admin_audit(request: Request) -> Response:
        denied = _admin_denied(request)
        if denied is not None:
            return denied
        service = _service(request)
        if service is None:
            return _error(AdminDependencyUnavailable("Admin service is not configured"))
        try:
            user_id = _text_param(request, "user_id", maximum=64)
            if user_id is not None:
                user_id = _path_uuid(user_id)
            tool_name = _text_param(request, "tool", maximum=100)
            status = _text_param(request, "status", maximum=20)
            limit = _int_param(request, "limit", default=50, minimum=1, maximum=200)
            offset = _int_param(request, "offset", default=0, minimum=0, maximum=1_000_000)
            rows, total = await service.list_activity(
                user_id=user_id,
                tool_name=tool_name,
                status=status,
                limit=limit,
                offset=offset,
            )
        except Exception as exc:
            return _error(exc)
        return JSONResponse(
            {"activity": rows, "total": total, "limit": limit, "offset": offset}
        )

    @server.custom_route("/admin/users/{user_id}/disable", methods=["POST"])
    async def admin_disable_user(request: Request) -> Response:
        denied = _admin_denied(request)
        if denied is not None:
            return denied
        service = _service(request)
        if service is None:
            return _error(AdminDependencyUnavailable("Admin service is not configured"))
        try:
            user, tokens_revoked, sessions_revoked = await service.disable_user(
                _path_uuid(request.path_params["user_id"]),
                actor_id=_actor_id(request),
            )
        except Exception as exc:
            return _error(exc)
        return JSONResponse(
            {
                "user": user,
                "disabled": True,
                "tokens_revoked": tokens_revoked,
                "sessions_revoked": sessions_revoked,
            }
        )

    @server.custom_route("/admin/users/{user_id}/enable", methods=["POST"])
    async def admin_enable_user(request: Request) -> Response:
        denied = _admin_denied(request)
        if denied is not None:
            return denied
        service = _service(request)
        if service is None:
            return _error(AdminDependencyUnavailable("Admin service is not configured"))
        try:
            user = await service.enable_user(
                _path_uuid(request.path_params["user_id"]),
                actor_id=_actor_id(request),
            )
        except Exception as exc:
            return _error(exc)
        return JSONResponse({"user": user, "disabled": False})

    @server.custom_route("/admin/users/{user_id}/revoke", methods=["POST"])
    async def admin_revoke_user(request: Request) -> Response:
        denied = _admin_denied(request)
        if denied is not None:
            return denied
        service = _service(request)
        if service is None:
            return _error(AdminDependencyUnavailable("Admin service is not configured"))
        try:
            user, tokens_revoked, sessions_revoked = await service.revoke_user(
                _path_uuid(request.path_params["user_id"]),
                actor_id=_actor_id(request),
            )
        except Exception as exc:
            return _error(exc)
        return JSONResponse(
            {
                "user": user,
                "tokens_revoked": tokens_revoked,
                "sessions_revoked": sessions_revoked,
            }
        )
