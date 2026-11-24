"""
Authentication & Authorization module.
"""

from src.mcp_server.auth.discovery import (
    get_metadata_response,
    get_protected_resource_metadata,
)
from src.mcp_server.auth.middleware import AuthMiddleware
from src.mcp_server.auth.token_validator import (
    ImmatureTokenError,
    InvalidAlgorithmError,
    InvalidAudienceError,
    InvalidClaimsError,
    InvalidIssuerError,
    InvalidSignatureError,
    TokenExpiredError,
    TokenValidationError,
    TokenValidator,
)
from src.mcp_server.auth.users import UserDisabledError, UserService

__all__ = [
    "AuthMiddleware",
    "get_metadata_response",
    "get_protected_resource_metadata",
    "TokenValidator",
    "TokenValidationError",
    "InvalidAlgorithmError",
    "TokenExpiredError",
    "ImmatureTokenError",
    "InvalidAudienceError",
    "InvalidIssuerError",
    "InvalidSignatureError",
    "InvalidClaimsError",
    "UserService",
    "UserDisabledError",
]
