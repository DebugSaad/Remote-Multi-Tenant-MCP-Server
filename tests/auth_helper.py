"""
Test utilities for generating JWT tokens and configured test validators.
Supports testing valid RS256 tokens and invalid configurations (none, HMAC, expired, wrong aud/iss).
"""

import time
from typing import Any
from unittest.mock import MagicMock
from cryptography.hazmat.primitives.asymmetric import rsa
import jwt

from src.mcp_server.auth.token_validator import TokenValidator
from src.mcp_server.config import settings

# Shared RSA test keypair for fast, deterministic unit test validation
TEST_PRIVATE_KEY = rsa.generate_private_key(
    public_exponent=65537,
    key_size=2048,
)
TEST_PUBLIC_KEY = TEST_PRIVATE_KEY.public_key()


def create_test_token(
    sub: str = "00000000-0000-0000-0000-000000000001",
    iss: str | None = None,
    aud: str | list[str] | None = None,
    scope: str | None = None,
    exp_offset: int = 3600,
    nbf_offset: int = 0,
    kid: str = "test-key-id",
    algorithm: str = "RS256",
    key: Any = None,
    custom_claims: dict[str, Any] | None = None,
) -> str:
    """Generate a JWT token with configurable claims and algorithms."""
    now = int(time.time())
    payload = {
        "sub": sub,
        "iss": iss or settings.auth_issuer_url,
        "aud": aud if aud is not None else settings.mcp_resource_url,
        "scope": settings.mcp_scope if scope is None else scope,
        "exp": now + exp_offset,
        "iat": now,
        "nbf": now + nbf_offset,
    }
    if custom_claims:
        payload.update(custom_claims)

    if key is not None:
        signing_key = key
    elif algorithm.startswith("RS"):
        signing_key = TEST_PRIVATE_KEY
    elif algorithm == "none":
        signing_key = ""
    else:
        signing_key = "secret_hmac_key_longer_than_32_bytes_test!"

    headers = {"kid": kid} if kid else {}
    return jwt.encode(payload, signing_key, algorithm=algorithm, headers=headers)


def get_test_token_validator() -> TokenValidator:
    """Return a TokenValidator configured with a mock JWKS returning the test RSA public key."""
    mock_jwks = MagicMock()
    mock_signing_key = MagicMock()
    mock_signing_key.key = TEST_PUBLIC_KEY
    mock_jwks.get_signing_key_from_jwt.return_value = mock_signing_key
    return TokenValidator(jwks_client=mock_jwks)


class MockUserService:
    """In-memory user service for fast, deterministic testing without DB dependency."""

    def __init__(self, disabled_subs: set[str] | None = None):
        self.disabled_subs = disabled_subs or set()
        self.users: dict[str, Any] = {}

    async def get_or_create_user(self, claims: dict[str, Any]) -> Any:
        import uuid
        from src.mcp_server.auth.users import UserDisabledError
        from src.mcp_server.shared.context import AuthenticatedUser

        sub = str(claims["sub"])
        if sub in self.disabled_subs:
            raise UserDisabledError(f"User account '{sub}' is disabled")

        if sub not in self.users:
            self.users[sub] = AuthenticatedUser(
                id=str(uuid.uuid5(uuid.NAMESPACE_DNS, sub)),
                external_id=sub,
                email=claims.get("email"),
                role="admin" if "admin" in (claims.get("realm_access") or {}).get("roles", []) else "user",
                is_active=True,
            )
        return self.users[sub]
