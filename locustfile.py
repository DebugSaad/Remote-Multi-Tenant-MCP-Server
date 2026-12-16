"""
Phase 9 Locust load test: 50 concurrent tenants with cross-tenant leak checks.

Every virtual user authenticates as its own Keycloak user, opens an MCP
Streamable HTTP session, and runs a mixed workload of note/task/audit/ping
tool calls. While doing so it:

- verifies every note and task returned by list tools belongs to its own
  tenant marker;
- attempts to read and delete notes owned by another randomly selected
  simulated tenant and requires the same "Not found" response as a missing id.

Prepare the Keycloak users once (default count 50):
    python scripts/setup_load_users.py --count 50

Then run the headless load test from the project root:
    locust -f locustfile.py --headless -u 50 -r 10 -t 60s \
        --host http://127.0.0.1:8000 \
        --html docs/load-test-report.html

Environment variables:
    LOAD_TEST_ISSUER_URL   Keycloak realm issuer (defaults to AUTH_ISSUER_URL)
    LOAD_TEST_CLIENT_ID    Public Keycloak client id (default mcp-inspector)
    LOAD_TEST_USER_PREFIX  Load user prefix (default loaduser)
    LOAD_TEST_PASSWORD     Load user password (default loadtest123)
    LOAD_TEST_TOKENS_FILE  Optional file with one pre-issued JWT per line
    LOAD_TEST_REPORT_PATH  Optional JSON summary output path
"""

from __future__ import annotations

from collections.abc import Iterator
import itertools
import json
import logging
import os
from pathlib import Path
import random
import sys
import threading
import uuid
from typing import Any

from locust import HttpUser, between, events, task
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))

from scripts.load_test_common import (
    decode_jwt_payload,
    extract_tool_value,
    load_username,
    parse_mcp_response,
)

logger = logging.getLogger(__name__)

AUTH_ISSUER_URL = os.getenv(
    "LOAD_TEST_ISSUER_URL",
    os.getenv("AUTH_ISSUER_URL", "http://localhost:8080/realms/mcp"),
).rstrip("/")
TOKEN_URL = f"{AUTH_ISSUER_URL}/protocol/openid-connect/token"
CLIENT_ID = os.getenv("LOAD_TEST_CLIENT_ID", "mcp-inspector")
USER_PREFIX = os.getenv("LOAD_TEST_USER_PREFIX", "loaduser")
PASSWORD = os.getenv("LOAD_TEST_PASSWORD", "loadtest123")
TOKENS_FILE = os.getenv("LOAD_TEST_TOKENS_FILE", "")
REPORT_PATH = os.getenv("LOAD_TEST_REPORT_PATH", "")

MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
}


class IsolationTracker:
    """Thread/greenlet-safe record of cross-tenant verification probes."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._notes: list[tuple[str, str]] = []
        self._tenants: set[str] = set()
        self.foreign_probes = 0
        self.list_checks = 0
        self.task_checks = 0
        self.leaks: list[str] = []

    def register_tenant(self, marker: str) -> None:
        with self._lock:
            self._tenants.add(marker)

    def register_note(self, note_id: str, owner_marker: str) -> None:
        with self._lock:
            self._notes.append((note_id, owner_marker))

    def random_foreign_note(self, owner_marker: str) -> tuple[str, str] | None:
        with self._lock:
            if len(self._notes) < 2:
                return None
            for _ in range(10):
                note_id, owner = random.choice(self._notes)
                if owner != owner_marker:
                    return note_id, owner
        return None

    def record_foreign_probe(self, passed: bool, detail: str) -> None:
        with self._lock:
            self.foreign_probes += 1
            if not passed:
                self.leaks.append(detail)

    def record_list_check(self, passed: bool, detail: str) -> None:
        with self._lock:
            self.list_checks += 1
            if not passed:
                self.leaks.append(detail)

    def record_task_check(self, passed: bool, detail: str) -> None:
        with self._lock:
            self.task_checks += 1
            if not passed:
                self.leaks.append(detail)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "simulated_tenants": len(self._tenants),
                "registered_notes": len(self._notes),
                "foreign_probes": self.foreign_probes,
                "list_checks": self.list_checks,
                "task_checks": self.task_checks,
                "leak_count": len(self.leaks),
                "leaks": list(self.leaks[:20]),
            }


TRACKER = IsolationTracker()
_USER_INDEXES = itertools.count()
_INDEX_LOCK = threading.Lock()
_TOKEN_CACHE: list[str] | None = None


def _next_user_index() -> int:
    with _INDEX_LOCK:
        return next(_USER_INDEXES)


def _load_token_file() -> list[str]:
    global _TOKEN_CACHE
    if _TOKEN_CACHE is None:
        path = Path(TOKENS_FILE)
        _TOKEN_CACHE = [
            line.strip()
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    return _TOKEN_CACHE


def acquire_token(index: int) -> str:
    """Return a unique tenant token for one virtual user."""
    if TOKENS_FILE:
        tokens = _load_token_file()
        if not tokens:
            raise RuntimeError(f"LOAD_TEST_TOKENS_FILE is empty: {TOKENS_FILE}")
        if index >= len(tokens):
            raise RuntimeError(
                f"Need at least {index + 1} tokens in {TOKENS_FILE}, found {len(tokens)}"
            )
        return tokens[index]

    username = load_username(USER_PREFIX, index)
    response = requests.post(
        TOKEN_URL,
        data={
            "grant_type": "password",
            "client_id": CLIENT_ID,
            "username": username,
            "password": PASSWORD,
        },
        timeout=15.0,
    )
    if response.status_code != 200:
        raise RuntimeError(
            f"Keycloak token request failed for {username} with {response.status_code}"
        )
    token = response.json().get("access_token")
    if not token:
        raise RuntimeError(f"Keycloak token response for {username} had no access_token")
    return str(token)


class TenantUser(HttpUser):
    """One simulated tenant with an independent MCP session."""

    abstract = False
    host = os.getenv("LOAD_TEST_HOST", "http://127.0.0.1:8000")
    # Paced to stay below the default 60 tokens/minute per-user refill while
    # still generating sustained mixed read/write traffic across 50 tenants.
    wait_time = between(2.5, 4.5)

    def on_start(self) -> None:
        self._request_id = 0
        self.user_index = _next_user_index()
        token = acquire_token(self.user_index)
        claims = decode_jwt_payload(token)
        subject = str(claims.get("sub") or f"user-{self.user_index}")
        self.tenant_marker = f"tenant-{subject}-{uuid.uuid4().hex[:6]}"
        TRACKER.register_tenant(self.tenant_marker)

        self.client.headers.update(
            {
                "Authorization": f"Bearer {token}",
                "Accept": MCP_HEADERS["Accept"],
            }
        )
        self._session_id: str | None = None
        self._initialize_session()

    def _record_failure(self, name: str, message: str) -> None:
        logger.error("%s: %s", name, message)
        self.environment.events.request.fire(
            request_type="ISOLATION",
            name=name,
            response_time=0,
            response_length=0,
            exception=AssertionError(message),
        )

    def _next_id(self) -> int:
        self._request_id += 1
        return self._request_id

    def _initialize_session(self) -> None:
        response = self.client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "phase9-locust", "version": "1.0"},
                },
            },
            name="mcp:initialize",
        )
        if response.status_code != 200:
            self._record_failure(
                "mcp_initialize",
                f"initialize returned {response.status_code}",
            )
            return
        session_id = response.headers.get("mcp-session-id")
        if not session_id:
            self._record_failure("mcp_initialize", "missing Mcp-Session-Id header")
            return
        self._session_id = session_id
        ack = self.client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers={"Mcp-Session-Id": session_id},
            name="mcp:notifications/initialized",
        )
        if ack.status_code not in (200, 202):
            self._record_failure(
                "mcp_initialized_ack",
                f"initialized notification returned {ack.status_code}",
            )

    def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        if not self._session_id:
            self._initialize_session()
            if not self._session_id:
                return None
        response = self.client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
            headers={"Mcp-Session-Id": self._session_id},
            name=f"mcp:{name}",
        )
        if response.status_code != 200:
            self._record_failure(
                f"tool_http_{name}",
                f"{name} returned HTTP {response.status_code}",
            )
            return None
        try:
            parsed = parse_mcp_response(response.text)
            if "error" in parsed:
                self._record_failure(
                    f"tool_rpc_{name}",
                    f"{name} returned JSON-RPC error {parsed['error']}",
                )
                return None
            result = parsed.get("result", {})
            if isinstance(result, dict) and result.get("isError"):
                self._record_failure(f"tool_error_{name}", f"{name} returned isError")
                return None
            return extract_tool_value(result)
        except Exception as exc:  # noqa: BLE001 - load-test failure must be recorded
            self._record_failure(f"tool_parse_{name}", f"{name} parse failed: {exc}")
            return None

    def _title(self, kind: str) -> str:
        return f"{self.tenant_marker}:{kind}:{uuid.uuid4().hex[:8]}"

    def _check_titles(self, items: Any, kind: str) -> None:
        if not isinstance(items, list):
            self._record_failure(
                f"{kind}_list_type",
                f"{kind} list returned {type(items).__name__}",
            )
            return
        leaks = [
            item.get("title")
            for item in items
            if not str(item.get("title", "")).startswith(f"{self.tenant_marker}:")
        ]
        passed = not leaks
        detail = (
            f"{self.tenant_marker} {kind} list leaked titles: {leaks[:3]}"
            if leaks
            else ""
        )
        if kind == "note":
            TRACKER.record_list_check(passed, detail)
        else:
            TRACKER.record_task_check(passed, detail)
        if not passed:
            self._record_failure(f"cross_tenant_{kind}_list", detail)

    @task(3)
    def create_and_list_notes(self) -> None:
        title = self._title("note")
        created = self.call_tool(
            "create_note",
            {"title": title, "content": f"private content for {self.tenant_marker}"},
        )
        if not isinstance(created, dict) or not created.get("id"):
            self._record_failure("create_note_result", f"unexpected result {created!r}")
            return
        TRACKER.register_note(str(created["id"]), self.tenant_marker)
        notes = self.call_tool("list_notes", {"limit": 100})
        self._check_titles(notes, "note")

    @task(2)
    def probe_foreign_note(self) -> None:
        candidate = TRACKER.random_foreign_note(self.tenant_marker)
        if candidate is None:
            return
        foreign_note_id, _ = candidate
        value = self.call_tool("get_note", {"id": foreign_note_id})
        if value is None:
            return
        passed = value == "Not found"
        detail = (
            f"{self.tenant_marker} read foreign note {foreign_note_id}: {value!r}"
        )
        TRACKER.record_foreign_probe(passed, detail)
        if not passed:
            self._record_failure("cross_tenant_read", detail)

        if random.random() < 0.5:
            deleted = self.call_tool("delete_note", {"id": foreign_note_id})
            if deleted is None:
                return
            passed = deleted == "Not found"
            detail = (
                f"{self.tenant_marker} deleted foreign note {foreign_note_id}: {deleted!r}"
            )
            TRACKER.record_foreign_probe(passed, detail)
            if not passed:
                self._record_failure("cross_tenant_delete", detail)

    @task(2)
    def create_and_complete_task(self) -> None:
        title = self._title("task")
        created = self.call_tool("add_task", {"title": title, "due_date": "2026-12-31"})
        if not isinstance(created, dict) or not created.get("id"):
            self._record_failure("add_task_result", f"unexpected result {created!r}")
            return
        tasks = self.call_tool("list_tasks", {"limit": 100})
        self._check_titles(tasks, "task")
        completed = self.call_tool("complete_task", {"id": created["id"]})
        if not isinstance(completed, dict) or completed.get("status") != "done":
            self._record_failure("complete_task_result", f"unexpected result {completed!r}")

    @task(1)
    def list_own_notes(self) -> None:
        notes = self.call_tool("list_notes", {"limit": 100})
        self._check_titles(notes, "note")

    @task(1)
    def review_activity(self) -> None:
        activity = self.call_tool("get_my_activity", {"limit": 10})
        if not isinstance(activity, list):
            self._record_failure("activity_result", f"unexpected result {activity!r}")

    @task(1)
    def ping(self) -> None:
        value = self.call_tool("ping", {})
        if value != "pong":
            self._record_failure("ping_result", f"expected pong, got {value!r}")


@events.test_stop.add_listener
def write_summary(environment, **kwargs) -> None:  # type: ignore[no-untyped-def]
    """Persist a small machine-readable summary and fail on any leak."""
    tracker = TRACKER.snapshot()
    total = environment.stats.total
    percentile = getattr(total, "get_response_time_percentile", None)
    p95 = percentile(0.95) if callable(percentile) else None
    summary = {
        "users": getattr(environment.runner, "target_user_count", None),
        "total_requests": total.num_requests,
        "total_failures": total.num_failures,
        "average_response_ms": total.avg_response_time,
        "p95_response_ms": p95,
        "isolation": tracker,
    }
    print(f"Phase 9 load test summary: {json.dumps(summary, default=str)}")
    if REPORT_PATH:
        report_file = Path(REPORT_PATH)
        report_file.parent.mkdir(parents=True, exist_ok=True)
        report_file.write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    if tracker["leak_count"] > 0:
        environment.process_exit_code = 1
