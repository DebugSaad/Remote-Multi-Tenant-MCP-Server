"""
Tenant context management.
Maintains the active request-scoped user context for MCP tool invocations and database RLS.
Populated from verified JWT claims and database user records in authentication middleware.
"""

from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any


@dataclass
class AuthenticatedUser:
    """Represents the authenticated tenant user in request context."""

    id: str  # internal database UUID in users.id
    external_id: str  # token 'sub' identity claim
    email: str | None = None
    role: str = "user"
    is_active: bool = True


# ContextVar for request-scoped tenant identity (internal UUID string)
_current_user_ctx: ContextVar[str | None] = ContextVar("current_user_id", default=None)
_current_user_obj_ctx: ContextVar[AuthenticatedUser | None] = ContextVar("current_user_obj", default=None)


def get_current_user_id() -> str:
    """
    Return the authenticated internal user ID (UUID string) for the current tool execution.

    Raises:
        RuntimeError: If called outside an authenticated request context.
    """
    user_id = _current_user_ctx.get()
    if not user_id:
        raise RuntimeError("No authenticated user context found for the current request.")
    return user_id


def get_current_user() -> AuthenticatedUser | None:
    """Return the active AuthenticatedUser object if present in context."""
    return _current_user_obj_ctx.get()


def set_current_user(user: AuthenticatedUser | None) -> tuple[Any, Any]:
    """Set the authenticated user record and internal user ID in request context."""
    if user is None:
        return (_current_user_ctx.set(None), _current_user_obj_ctx.set(None))
    return (_current_user_ctx.set(user.id), _current_user_obj_ctx.set(user))


def reset_current_user(tokens: tuple[Any, Any]) -> None:
    """Reset the request-scoped user context using tokens from set_current_user."""
    id_token, obj_token = tokens
    _current_user_ctx.reset(id_token)
    _current_user_obj_ctx.reset(obj_token)


def set_current_user_id(user_id: str | None) -> None:
    """Set the active tenant user UUID string directly in context."""
    _current_user_ctx.set(user_id)
