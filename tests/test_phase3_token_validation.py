"""
Automated test suite for Phase 3: Token Validation.
Verifies:
1. PyJWT JWKS client usage and caching.
2. RS256 algorithm enforcement and rejection of 'none' and HMAC (HS256) algorithms.
3. Signature, exp, nbf, iss, and aud validation (must match MCP_RESOURCE_URL).
4. Blocking anonymous and invalid callers before the MCP SDK can create a session.
"""

import time
from unittest.mock import MagicMock, patch
from cryptography.hazmat.primitives.asymmetric import rsa
import httpx
import pytest
from starlette.testclient import TestClient

from src.mcp_server.auth.token_validator import (
    ImmatureTokenError,
    InvalidAlgorithmError,
    InvalidAudienceError,
    InvalidIssuerError,
    TokenExpiredError,
    TokenValidationError,
    TokenValidator,
)
from src.mcp_server.config import settings
from src.mcp_server.main import create_app
from tests.auth_helper import (
    TEST_PRIVATE_KEY,
    TEST_PUBLIC_KEY,
    create_test_token,
    get_test_token_validator,
)


# ==============================================================================
# 1. Keycloak Live Integration (when Keycloak is available)
# ==============================================================================


def test_keycloak_live_token_validation() -> None:
    """Fetch a real access token from Keycloak, validate claims, signature, and aud."""
    try:
        res = httpx.post(
            f"{settings.auth_issuer_url}/protocol/openid-connect/token",
            data={
                "client_id": "mcp-inspector",
                "username": "ali",
                "password": "password123",
                "grant_type": "password",
            },
            timeout=5.0,
        )
    except Exception as exc:
        pytest.skip(f"Keycloak container not reachable on {settings.auth_issuer_url}: {exc}")

    if res.status_code != 200:
        pytest.skip(f"Keycloak user ali authentication failed: {res.text}")

    token = res.json()["access_token"]

    # Use default TokenValidator connected to real Keycloak JWKS endpoint
    validator = TokenValidator()
    claims = validator.validate_token(token)

    assert claims["preferred_username"] == "ali"
    assert claims["iss"] == settings.auth_issuer_url
    # Verify aud contains this server's MCP_RESOURCE_URL
    aud = claims["aud"]
    if isinstance(aud, list):
        assert settings.mcp_resource_url in aud
    else:
        assert aud == settings.mcp_resource_url


# ==============================================================================
# 2. Algorithm Enforcement: RS256 only, reject none and HMAC
# ==============================================================================


def test_reject_none_algorithm() -> None:
    """Ensure tokens with alg='none' are rejected and cannot open a session."""
    validator = get_test_token_validator()
    app = create_app(token_validator=validator)
    none_token = create_test_token(algorithm="none")

    with TestClient(app, base_url="http://localhost:8000") as client:
        res = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {none_token}"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test"}},
            },
        )
        assert res.status_code == 401
        assert "mcp-session-id" not in res.headers
        data = res.json()
        assert data["error"] == "invalid_token"
        assert "not allowed" in data["error_description"].lower()


def test_reject_hmac_algorithm() -> None:
    """Ensure tokens with HMAC algorithms (HS256) are rejected and cannot open a session."""
    validator = get_test_token_validator()
    app = create_app(token_validator=validator)
    hmac_token = create_test_token(algorithm="HS256")

    with TestClient(app, base_url="http://localhost:8000") as client:
        res = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {hmac_token}"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test"}},
            },
        )
        assert res.status_code == 401
        assert "mcp-session-id" not in res.headers
        data = res.json()
        assert data["error"] == "invalid_token"
        assert "not allowed" in data["error_description"].lower()


# ==============================================================================
# 3. Claims Verification: exp, nbf, iss, aud, and signature
# ==============================================================================


def test_reject_expired_token() -> None:
    """Tokens with past expiration timestamp (exp) must be rejected with 401."""
    validator = get_test_token_validator()
    app = create_app(token_validator=validator)
    expired_token = create_test_token(exp_offset=-120)  # expired 2 minutes ago

    with TestClient(app, base_url="http://localhost:8000") as client:
        res = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {expired_token}"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test"}},
            },
        )
        assert res.status_code == 401
        assert "mcp-session-id" not in res.headers
        data = res.json()
        assert data["error"] == "invalid_token"
        assert "expired" in data["error_description"].lower()


def test_reject_immature_token_nbf() -> None:
    """Tokens with future not-before timestamp (nbf) must be rejected with 401."""
    validator = get_test_token_validator()
    app = create_app(token_validator=validator)
    future_token = create_test_token(nbf_offset=600)  # valid only in 10 minutes

    with TestClient(app, base_url="http://localhost:8000") as client:
        res = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {future_token}"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test"}},
            },
        )
        assert res.status_code == 401
        assert "mcp-session-id" not in res.headers
        data = res.json()
        assert data["error"] == "invalid_token"
        assert "not yet valid" in data["error_description"].lower() or "nbf" in data["error_description"].lower()


def test_reject_audience_mismatch() -> None:
    """Tokens with an audience that does not equal MCP_RESOURCE_URL must be rejected."""
    validator = get_test_token_validator()
    app = create_app(token_validator=validator)
    wrong_aud_token = create_test_token(aud="http://rogue-resource-server.internal")

    with TestClient(app, base_url="http://localhost:8000") as client:
        res = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {wrong_aud_token}"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test"}},
            },
        )
        assert res.status_code == 401
        assert "mcp-session-id" not in res.headers
        data = res.json()
        assert data["error"] == "invalid_token"
        assert "audience" in data["error_description"].lower()


def test_reject_issuer_mismatch() -> None:
    """Tokens issued by an untrusted or unexpected issuer must be rejected."""
    validator = get_test_token_validator()
    app = create_app(token_validator=validator)
    wrong_iss_token = create_test_token(iss="http://rogue-keycloak.com/realms/evil")

    with TestClient(app, base_url="http://localhost:8000") as client:
        res = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {wrong_iss_token}"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test"}},
            },
        )
        assert res.status_code == 401
        assert "mcp-session-id" not in res.headers
        data = res.json()
        assert data["error"] == "invalid_token"
        assert "issuer" in data["error_description"].lower()


def test_reject_invalid_signature() -> None:
    """Tokens signed by an untrusted RSA private key must fail signature verification."""
    # Generate an independent untrusted RSA key
    untrusted_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    invalid_sig_token = create_test_token(key=untrusted_key)

    validator = get_test_token_validator()
    app = create_app(token_validator=validator)

    with TestClient(app, base_url="http://localhost:8000") as client:
        res = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {invalid_sig_token}"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test"}},
            },
        )
        assert res.status_code == 401
        assert "mcp-session-id" not in res.headers
        data = res.json()
        assert data["error"] == "invalid_token"


# ==============================================================================
# 4. Session Protection: Anonymous callers cannot open sessions
# ==============================================================================


def test_anonymous_caller_cannot_create_session() -> None:
    """Anonymous callers cannot initialize or obtain an MCP session."""
    validator = get_test_token_validator()
    app = create_app(token_validator=validator)

    with TestClient(app, base_url="http://localhost:8000") as client:
        # 1. Missing Authorization header completely
        res = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "anon"}},
            },
        )
        assert res.status_code == 401
        assert "mcp-session-id" not in res.headers
        assert "WWW-Authenticate" in res.headers

        # 2. Garbage Bearer token
        res_garbage = client.post(
            "/mcp",
            headers={"Authorization": "Bearer not-a-valid-jwt-token"},
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "anon"}},
            },
        )
        assert res_garbage.status_code == 401
        assert "mcp-session-id" not in res_garbage.headers


def test_valid_token_initializes_session_and_sets_user_context() -> None:
    """A valid RS256 token successfully passes auth, sets user context, and opens session."""
    validator = get_test_token_validator()
    app = create_app(token_validator=validator)
    tenant_sub = "12345678-1234-1234-1234-123456789abc"
    valid_token = create_test_token(sub=tenant_sub)

    with TestClient(app, base_url="http://localhost:8000") as client:
        res = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {valid_token}"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "test-runner", "version": "1.0"},
                },
            },
        )
        assert res.status_code == 200
        assert "mcp-session-id" in res.headers
        session_id = res.headers["mcp-session-id"]
        assert len(session_id) > 0


# ==============================================================================
# 5. JWKS Key Caching Verification
# ==============================================================================


def test_jwks_client_caches_keys() -> None:
    """Verify PyJWKClient key caching: get_signing_key has LRU cache and jwk_set_cache is active."""
    validator = TokenValidator()
    # Ensure caching is configured on the PyJWKClient instance
    assert validator.jwks_client.jwk_set_cache is not None
    assert validator.jwks_client.jwk_set_cache.lifespan == 300
    assert hasattr(validator.jwks_client.get_signing_key, "cache_info")
    assert validator.allowed_algorithms == ["RS256"]


def test_reject_missing_mcp_scope() -> None:
    """Tokens without the required 'mcp' scope must be rejected with 401 insufficient_scope."""
    validator = get_test_token_validator()
    app = create_app(token_validator=validator)
    token_without_scope = create_test_token(scope="profile email")

    with TestClient(app, base_url="http://localhost:8000") as client:
        res = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {token_without_scope}"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test"}},
            },
        )
        assert res.status_code == 401
        assert "mcp-session-id" not in res.headers
        assert res.json()["error"] == "insufficient_scope"


def test_health_prefix_route_requires_auth() -> None:
    """Routes starting with /health (other than exact /health) must not bypass auth."""
    validator = get_test_token_validator()
    app = create_app(token_validator=validator)

    with TestClient(app, base_url="http://localhost:8000") as client:
        res = client.get("/health-admin")
        assert res.status_code == 401
