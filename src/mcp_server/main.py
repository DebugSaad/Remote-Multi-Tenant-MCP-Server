"""
Remote Multi-Tenant MCP Server.
Built with the official MCP Python SDK v2 using MCPServer (ignoring FastMCP).
Phase 8: Administrative user management, disabling, and token revocation,
built on the Phase 7 audit, metrics, health, and structured logging stack.
"""

from contextlib import asynccontextmanager
import uvicorn
from mcp.server import MCPServer
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from src.mcp_server.admin.db import close_admin_db
from src.mcp_server.admin.routes import register_admin_routes
from src.mcp_server.admin.service import AdminService
from src.mcp_server.audit.instrumentation import instrument_server
from src.mcp_server.audit.tools import register_audit_tools
from src.mcp_server.auth.discovery import get_metadata_response
from src.mcp_server.auth.middleware import AuthMiddleware
from src.mcp_server.auth.token_validator import TokenValidator
from src.mcp_server.auth.users import UserService
from src.mcp_server.config import settings
from src.mcp_server.notes.tools import register_notes_tools
from src.mcp_server.observability.json_logging import configure_logging
from src.mcp_server.observability.request_context import RequestContextMiddleware
from src.mcp_server.observability.routes import register_observability_routes
from src.mcp_server.rate_limit.limiter import RedisRateLimiter
from src.mcp_server.sessions.manager import RedisStreamableHTTPSessionManager
from src.mcp_server.sessions.store import RedisSessionStore
from src.mcp_server.shared.db import close_db, init_db
from src.mcp_server.tasks.tools import register_tasks_tools

# 1. Initialize the low-level MCPServer instance
server = MCPServer(
    name="remote-mcp-server",
    version="0.5.0",
)

# 2. Keep 'ping' tool as a lightweight sanity check
@server.tool(name="ping", description="Health ping tool that returns 'pong'")
def ping() -> str:
    """Simple ping tool returning 'pong'."""
    return "pong"

# 3. Register Phase 2 Domain Tools and the Phase 7 activity tool
register_notes_tools(server)
register_tasks_tools(server)
register_audit_tools(server)

# 4. Observe every tool call exactly once (audit, metrics, structured log)
instrument_server(server)

# 5. Health checks and internal-only Prometheus metrics
register_observability_routes(server)

# 6. Register Phase 8 Admin endpoints
register_admin_routes(server)

# 7. OAuth 2.0 Protected Resource Metadata Endpoints (RFC 9728)
@server.custom_route("/.well-known/oauth-protected-resource", methods=["GET", "OPTIONS"])
async def oauth_protected_resource(request: Request) -> Response:
    """Return RFC 9728 Protected Resource Metadata (root path)."""
    return get_metadata_response(request)


@server.custom_route("/.well-known/oauth-protected-resource/mcp", methods=["GET", "OPTIONS"])
async def oauth_protected_resource_mcp(request: Request) -> Response:
    """Return RFC 9728 Protected Resource Metadata (/mcp suffixed path)."""
    return get_metadata_response(request)

# 8. Application Factory for Streamable HTTP ASGI application
transport_security = TransportSecuritySettings(
    enable_dns_rebinding_protection=settings.app_env != "development"
)


def create_app(
    token_validator: TokenValidator | None = None,
    user_service: type[UserService] | UserService | None = None,
    rate_limiter: RedisRateLimiter | None = None,
    session_store: RedisSessionStore | None = None,
    admin_service: AdminService | None = None,
) -> Starlette:
    """Create a new Starlette application instance with lifespan DB management and auth."""
    configure_logging()
    limiter = rate_limiter or RedisRateLimiter(
        settings.redis_url,
        burst=settings.rate_limit_burst,
        per_minute=settings.rate_limit_per_minute,
        write_cost=settings.rate_limit_write_cost,
        key_ttl_seconds=settings.rate_limit_key_ttl_seconds,
    )
    store = session_store or RedisSessionStore(
        settings.redis_url,
        ttl_seconds=settings.session_ttl_seconds,
        max_events=settings.session_event_buffer_max,
    )
    admin = admin_service or AdminService(session_store=store)
    session_manager = RedisStreamableHTTPSessionManager(
        server._lowlevel_server,
        store,
        security_settings=transport_security,
        max_request_body_size=settings.max_request_bytes,
        session_idle_timeout=settings.session_ttl_seconds,
    )
    app_instance = Starlette(
        routes=[
            Route("/mcp", endpoint=StreamableHTTPASGIApp(session_manager)),
            *server._custom_starlette_routes,
        ],
        lifespan=lambda starlette_app: session_manager.run(),
    )
    app_instance.state.session_manager = session_manager
    app_instance.state.session_store = store
    app_instance.state.admin_service = admin
    _original_lifespan = app_instance.router.lifespan_context

    @asynccontextmanager
    async def app_lifespan(starlette_app: Starlette):
        await close_db()
        await close_admin_db()
        init_db()
        try:
            async with _original_lifespan(starlette_app):
                yield
        finally:
            await close_db()
            await close_admin_db()
            await limiter.close()
            await store.close()
            close_admin_service = getattr(admin, "close", None)
            if close_admin_service is not None:
                await close_admin_service()

    app_instance.router.lifespan_context = app_lifespan
    app_instance.add_middleware(
        AuthMiddleware,
        token_validator=token_validator,
        user_service=user_service,
        rate_limiter=limiter,
    )
    # Added last so it is the outermost middleware and every request, including
    # rejected authentication attempts, receives a correlation ID.
    app_instance.add_middleware(RequestContextMiddleware)
    return app_instance


app = create_app()

if __name__ == "__main__":
    uvicorn.run(
        "src.mcp_server.main:app",
        host=settings.app_host,
        port=settings.app_port,
        reload=True,
    )
