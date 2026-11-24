"""
Token validation module for OAuth 2.1 / OIDC access tokens (Phase 3).
Uses PyJWT with PyJWKClient for key retrieval and caching.
Enforces RS256 signatures and validates signature, exp, nbf, iss, and aud.
"""

from typing import Any
import jwt
from jwt import PyJWKClient

from src.mcp_server.config import settings


class TokenValidationError(Exception):
    """Exception raised on any token validation failure."""

    def __init__(self, message: str, error_code: str = "invalid_token"):
        super().__init__(message)
        self.message = message
        self.error_code = error_code


# Aliases for backwards compatibility
InvalidAlgorithmError = TokenValidationError
TokenExpiredError = TokenValidationError
ImmatureTokenError = TokenValidationError
InvalidAudienceError = TokenValidationError
InvalidIssuerError = TokenValidationError
InvalidSignatureError = TokenValidationError
InvalidClaimsError = TokenValidationError


class TokenValidator:
    """
    Validates OAuth 2.1 Bearer access tokens using PyJWT and PyJWKClient.
    
    Features:
    - JWKS key retrieval with caching (JWK set and individual signing keys).
    - Strict RS256 algorithm enforcement; explicitly rejects 'none' and HMAC.
    - Full verification of signature, exp, nbf, iss, and aud (MCP_RESOURCE_URL).
    - Rejection of invalid tokens before session creation.
    """

    ALLOWED_ALGORITHMS = ["RS256"]
    DISALLOWED_ALGORITHMS = ["none", "HS256", "HS384", "HS512"]

    def __init__(
        self,
        jwks_url: str | None = None,
        issuer: str | None = None,
        audience: str | None = None,
        required_scope: str | None = None,
        allowed_algorithms: list[str] | None = None,
        jwks_client: PyJWKClient | None = None,
    ):
        self.jwks_url = jwks_url or settings.auth_jwks_url
        self.issuer = issuer or settings.auth_issuer_url
        self.audience = audience or settings.mcp_resource_url
        self.required_scope = settings.mcp_scope if required_scope is None else required_scope
        self.allowed_algorithms = allowed_algorithms or self.ALLOWED_ALGORITHMS

        # PyJWKClient caches both the JWK set and individual keys
        self.jwks_client = jwks_client or PyJWKClient(
            uri=self.jwks_url,
            cache_keys=True,
            max_cached_keys=32,
            cache_jwk_set=True,
            lifespan=300,
        )

    def validate_token(self, token: str) -> dict[str, Any]:
        """Validate an encoded JWT access token string and return verified claims."""
        if not token or not isinstance(token, str):
            raise TokenValidationError("Token string must be provided and non-empty")

        # 1. Inspect unverified header for algorithm checks
        try:
            unverified_header = jwt.get_unverified_header(token)
        except jwt.DecodeError as e:
            raise TokenValidationError(f"Malformed token header: {e}") from e

        alg = unverified_header.get("alg")
        if not alg or alg in self.DISALLOWED_ALGORITHMS or alg not in self.allowed_algorithms:
            raise TokenValidationError(
                f"Algorithm '{alg}' is not allowed. Only RS256 signatures are accepted."
            )

        # 2. Retrieve signing key from JWKS client (uses cached keys)
        try:
            signing_key = self.jwks_client.get_signing_key_from_jwt(token)
        except Exception as e:
            raise TokenValidationError(f"Unable to retrieve signing key from JWKS: {e}") from e

        # 3. Cryptographic signature and claim verification
        try:
            claims = jwt.decode(
                token,
                signing_key.key,
                algorithms=self.allowed_algorithms,
                audience=self.audience,
                issuer=self.issuer,
                options={
                    "verify_signature": True,
                    "verify_exp": True,
                    "verify_nbf": True,
                    "verify_iss": True,
                    "verify_aud": True,
                    "require": ["exp", "iss", "aud"],
                },
            )
        except jwt.ExpiredSignatureError:
            raise TokenValidationError("Token has expired")
        except jwt.ImmatureSignatureError:
            raise TokenValidationError("Token is not yet valid (nbf)")
        except jwt.InvalidAudienceError:
            raise TokenValidationError(f"Token audience mismatch: must include '{self.audience}'")
        except jwt.InvalidIssuerError:
            raise TokenValidationError(f"Token issuer mismatch: expected '{self.issuer}'")
        except jwt.InvalidAlgorithmError as e:
            raise TokenValidationError(f"Algorithm not allowed: {e}")
        except jwt.PyJWTError as e:
            raise TokenValidationError(f"Token validation failed: {e}")

        # 4. Enforce required OAuth scope
        if self.required_scope:
            token_scopes = str(claims.get("scope", "")).split()
            if self.required_scope not in token_scopes:
                raise TokenValidationError(
                    f"Missing required scope '{self.required_scope}'",
                    error_code="insufficient_scope",
                )

        return claims
