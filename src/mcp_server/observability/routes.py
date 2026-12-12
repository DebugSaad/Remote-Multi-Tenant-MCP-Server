"""
Public observability routes.

``/metrics`` is intentionally not authenticated with a bearer token: Prometheus
does not carry one. Instead it is restricted to the configured internal
networks (TRD T-SEC-10). The direct socket peer address is used; forwarded
headers are ignored because a client can forge them.
"""

from __future__ import annotations

import ipaddress
import logging

from mcp.server import MCPServer
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from src.mcp_server.config import settings
from src.mcp_server.observability.health import check_health, refresh_runtime_gauges
from src.mcp_server.observability.metrics import render_metrics

logger = logging.getLogger(__name__)


def _allowed_networks() -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    networks: list[ipaddress._BaseNetwork] = []
    for raw in settings.metrics_allowed_networks.split(","):
        value = raw.strip()
        if not value:
            continue
        try:
            networks.append(ipaddress.ip_network(value, strict=False))
        except ValueError:
            logger.warning("Ignoring invalid METRICS_ALLOWED_NETWORKS entry: %s", value)
    return networks


def _client_is_internal(request: Request) -> bool:
    """Return True only for a directly connected address in an allowed CIDR."""
    client = request.client
    if client is None or not client.host:
        return False
    try:
        address = ipaddress.ip_address(client.host)
    except ValueError:
        # Non-IP peers (for example a test transport name) are not trusted.
        return False
    return any(address in network for network in _allowed_networks())


def register_observability_routes(server: MCPServer) -> None:
    """Register ``/health`` and ``/metrics`` on the MCP Starlette app."""

    @server.custom_route("/health", methods=["GET"])
    async def health(request: Request) -> Response:
        payload, status_code = await check_health(
            getattr(request.app.state, "session_store", None)
        )
        return JSONResponse(payload, status_code=status_code)

    @server.custom_route("/metrics", methods=["GET"])
    async def metrics(request: Request) -> Response:
        if not settings.metrics_enabled:
            return JSONResponse(
                {"error": "not_found", "error_description": "Not found"},
                status_code=404,
            )
        if not _client_is_internal(request):
            logger.warning("Rejected /metrics scrape from %s", request.client.host if request.client else "unknown")
            return JSONResponse(
                {"error": "forbidden", "error_description": "Access denied"},
                status_code=403,
            )

        refresh_runtime_gauges(getattr(request.app.state, "session_manager", None))
        body, content_type = render_metrics()
        return Response(body, media_type=content_type)
