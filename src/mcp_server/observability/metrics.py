"""
Prometheus metrics for the MCP gateway.

Metric names and labels follow TRD section 10.2. User IDs are deliberately
never used as labels: they are high-cardinality and would also expose tenant
identifiers through the scrape endpoint.

The module owns a private ``CollectorRegistry`` so importing the application
twice (tests do this) cannot raise duplicate-registration errors. All callers
use the module-level helper functions instead of holding metric objects, which
also makes ``reset_metrics`` safe for tests.
"""

from __future__ import annotations

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)


class _Metrics:
    """One isolated set of MCP metric collectors."""

    def __init__(self) -> None:
        self.registry = CollectorRegistry()

        self.requests_total = Counter(
            "mcp_requests_total",
            "Tool calls handled by the MCP server.",
            ["tool", "status"],
            registry=self.registry,
        )
        self.request_duration = Histogram(
            "mcp_request_duration_seconds",
            "Tool execution duration in seconds.",
            ["tool"],
            buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
            registry=self.registry,
        )
        self.rate_limited_total = Counter(
            "mcp_rate_limited_total",
            "Requests rejected by the per-user rate limiter.",
            registry=self.registry,
        )
        self.auth_failures_total = Counter(
            "mcp_auth_failures_total",
            "Authentication failures by reason.",
            ["reason"],
            registry=self.registry,
        )
        self.active_sessions = Gauge(
            "mcp_active_sessions",
            "Sessions currently held by this process.",
            registry=self.registry,
        )
        self.db_pool_in_use = Gauge(
            "mcp_db_pool_in_use",
            "Database connections currently checked out of the pool.",
            registry=self.registry,
        )


_metrics = _Metrics()


def record_request(
    tool: str,
    status: str,
    duration_seconds: float | None = None,
) -> None:
    """Count one tool request and, when executed, observe its duration."""
    _metrics.requests_total.labels(tool=tool, status=status).inc()
    if duration_seconds is not None and status != "rate_limited":
        _metrics.request_duration.labels(tool=tool).observe(max(0.0, duration_seconds))


def record_rate_limited() -> None:
    """Count one request rejected by the rate limiter."""
    _metrics.rate_limited_total.inc()


def record_auth_failure(reason: str) -> None:
    """Count an authentication failure with a bounded reason label."""
    _metrics.auth_failures_total.labels(reason=reason).inc()


def set_active_sessions(count: int) -> None:
    """Publish the number of sessions held by this process."""
    _metrics.active_sessions.set(max(0, count))


def set_db_pool_in_use(count: int) -> None:
    """Publish the number of checked-out database connections."""
    _metrics.db_pool_in_use.set(max(0, count))


def render_metrics() -> tuple[bytes, str]:
    """Return the current registry in Prometheus text exposition format."""
    return generate_latest(_metrics.registry), CONTENT_TYPE_LATEST


def reset_metrics() -> None:
    """
    Replace the collector set with fresh zeroed metrics.

    Tests use this to assert exact counter values without ordering assumptions.
    Application code never calls it.
    """
    global _metrics
    _metrics = _Metrics()
