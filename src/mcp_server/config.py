"""
Configuration management using pydantic-settings.
Loads environment variables from .env and environment.
"""

from functools import lru_cache
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application configuration and database connection settings."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Application settings
    app_env: str = Field(default="development", alias="APP_ENV")
    app_host: str = Field(default="127.0.0.1", alias="APP_HOST")
    app_port: int = Field(default=8000, alias="APP_PORT")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")
    log_json: bool = Field(
        default=True,
        alias="LOG_JSON",
        description="Emit structured JSON logs instead of plain text",
    )
    max_request_bytes: int = Field(default=1048576, alias="MAX_REQUEST_BYTES")
    request_id_header: str = Field(
        default="X-Request-ID",
        alias="REQUEST_ID_HEADER",
        description="Header used to accept or return a request ID",
    )

    # Health checks
    health_check_timeout_seconds: float = Field(
        default=5.0,
        ge=0.1,
        alias="HEALTH_CHECK_TIMEOUT_SECONDS",
        description="Timeout for each PostgreSQL and Redis health probe",
    )

    # Prometheus metrics exposure
    metrics_enabled: bool = Field(
        default=True,
        alias="METRICS_ENABLED",
        description="Expose GET /metrics",
    )
    metrics_allowed_networks: str = Field(
        default="127.0.0.0/8,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16",
        alias="METRICS_ALLOWED_NETWORKS",
        description="Comma-separated CIDRs allowed to scrape /metrics",
    )

    # Database URLs
    database_url: str = Field(
        ...,
        alias="DATABASE_URL",
        description="Standard tenant database connection using app_user (strictly subject to RLS)",
    )
    migration_database_url: str = Field(
        ...,
        alias="MIGRATION_DATABASE_URL",
        description="Owner/superuser connection using postgres for DDL operations and migrations",
    )
    admin_database_url: str | None = Field(
        default=None,
        alias="ADMIN_DATABASE_URL",
        description="Dedicated admin pool for system inspection",
    )
    admin_request_timeout_seconds: float = Field(
        default=5.0,
        ge=0.1,
        alias="ADMIN_REQUEST_TIMEOUT_SECONDS",
        description="Timeout for Keycloak Admin API calls and admin operations",
    )

    # Redis settings
    redis_url: str = Field(
        default="redis://127.0.0.1:6379/0",
        alias="REDIS_URL",
        description="Redis connection URL for rate limiting and sessions",
    )

    # Session management (Redis-backed, cross-instance)
    session_ttl_seconds: int = Field(
        default=1800,
        ge=1,
        alias="SESSION_TTL_SECONDS",
        description="Sliding session and event-buffer expiry in seconds",
    )
    session_event_buffer_max: int = Field(
        default=1000,
        ge=1,
        alias="SESSION_EVENT_BUFFER_MAX",
        description="Maximum number of buffered stream events kept per session",
    )

    # Rate limiting (token bucket per user)
    rate_limit_burst: int = Field(
        default=20,
        ge=1,
        alias="RATE_LIMIT_BURST",
        description="Maximum token bucket capacity (burst) per user",
    )
    rate_limit_per_minute: int = Field(
        default=60,
        ge=1,
        alias="RATE_LIMIT_PER_MINUTE",
        description="Token refill rate per minute for each user",
    )
    rate_limit_write_cost: int = Field(
        default=2,
        ge=1,
        alias="RATE_LIMIT_WRITE_COST",
        description="Token cost for write tools; read tools cost one token",
    )
    rate_limit_key_ttl_seconds: int = Field(
        default=600,
        ge=1,
        alias="RATE_LIMIT_KEY_TTL_SECONDS",
        description="Idle expiry for Redis rate-limit keys (seconds)",
    )
    rate_limit_fail_open_reads: bool = Field(
        default=True,
        alias="RATE_LIMIT_FAIL_OPEN_READS",
        description="Allow read tools when Redis is unavailable; writes always fail closed",
    )

    # OAuth 2.1 & Keycloak settings
    mcp_resource_url: str = Field(
        default="http://localhost:8000",
        alias="MCP_RESOURCE_URL",
        description="Public base URL of this MCP resource server",
    )
    auth_issuer_url: str = Field(
        default="http://localhost:8080/realms/mcp",
        alias="AUTH_ISSUER_URL",
        description="Keycloak authorization server issuer URL",
    )
    auth_jwks_url: str = Field(
        default="http://localhost:8080/realms/mcp/protocol/openid-connect/certs",
        alias="AUTH_JWKS_URL",
        description="JWKS certificate endpoint for token signature verification",
    )
    mcp_scope: str = Field(
        default="mcp",
        alias="MCP_SCOPE",
        description="Required OAuth scope for MCP access",
    )
    admin_role_name: str = Field(
        default="admin",
        alias="ADMIN_ROLE_NAME",
        description="Keycloak role name for administrative access",
    )

    # Keycloak Admin API (used to revoke sessions and refresh tokens)
    keycloak_admin_url: str | None = Field(
        default=None,
        alias="KEYCLOAK_ADMIN_URL",
        description="Keycloak Admin API base, for example http://localhost:8080/admin/realms/mcp",
    )
    keycloak_admin_user: str = Field(
        default="admin",
        alias="KEYCLOAK_ADMIN_USER",
        description="Keycloak admin username for the Admin REST API",
    )
    keycloak_admin_password: str | None = Field(
        default=None,
        alias="KEYCLOAK_ADMIN_PASSWORD",
        description="Keycloak admin password for the Admin REST API",
    )
    keycloak_admin_realm: str = Field(
        default="master",
        alias="KEYCLOAK_ADMIN_REALM",
        description="Realm used to obtain the Keycloak admin token",
    )
    keycloak_admin_client_id: str = Field(
        default="admin-cli",
        alias="KEYCLOAK_ADMIN_CLIENT_ID",
        description="Client used to obtain the Keycloak admin token",
    )


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings instance."""
    return Settings()


# Singleton settings instance
settings = get_settings()
