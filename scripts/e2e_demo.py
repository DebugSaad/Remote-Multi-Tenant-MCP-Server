"""
Phase 9 end-to-end demo script.

Exercises a running local server through the public interfaces:
1. Health, OAuth protected-resource discovery, and the 401 challenge.
2. Two independent tenant logins and MCP sessions with tool discovery.
3. Notes/tasks CRUD plus cross-tenant read/delete/update isolation checks.
4. Per-user audit visibility via ``get_my_activity``.
5. Admin user inspection, audit inspection, disable/enable, and revocation.
6. Prometheus metrics exposition (when the local network allows it).

Prerequisites: local Docker Compose services, migrations applied, Keycloak
configured with ``ali`` (tenant) and ``sara`` (admin), and the server running.
Run from the project root:

    python scripts/e2e_demo.py

For a read-only admin demo, add ``--skip-admin-mutations``. Tokens can be
supplied directly with ``--token-a``, ``--token-b``, and ``--admin-token``.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import uuid
from typing import Any
from urllib.parse import urlsplit

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.load_test_common import (
    decode_jwt_payload,
    extract_tool_value,
    parse_mcp_response,
)


class DemoFailure(RuntimeError):
    """Raised when a demo assertion fails."""


class DemoStepFailed(DemoFailure):
    """Raised when an HTTP request in the demo fails."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise DemoFailure(message)


def _json_error(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


class McpClient:
    """Small MCP Streamable HTTP client for one authenticated tenant."""

    def __init__(self, base_url: str, token: str) -> None:
        self._client = httpx.Client(
            base_url=base_url,
            timeout=20.0,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json, text/event-stream",
            },
        )
        self.session_id: str | None = None
        self._request_id = 0

    def close(self) -> None:
        self._client.close()

    def _next_id(self) -> int:
        self._request_id += 1
        return self._request_id

    def initialize(self) -> None:
        response = self._client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "phase9-demo", "version": "1.0"},
                },
            },
        )
        if response.status_code != 200:
            raise DemoStepFailed(
                f"MCP initialize failed with {response.status_code}: {response.text[:200]}"
            )
        session_id = response.headers.get("mcp-session-id")
        require(bool(session_id), "MCP initialize did not return Mcp-Session-Id")
        self.session_id = session_id

        ack = self._client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers={"Mcp-Session-Id": session_id},
        )
        require(
            ack.status_code in (200, 202),
            f"notifications/initialized returned {ack.status_code}",
        )

    def list_tools(self) -> list[str]:
        require(self.session_id is not None, "MCP session is not initialized")
        response = self._client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "tools/list",
                "params": {},
            },
            headers={"Mcp-Session-Id": self.session_id},
        )
        if response.status_code != 200:
            raise DemoStepFailed(f"tools/list returned {response.status_code}")
        parsed = parse_mcp_response(response.text)
        require("result" in parsed, f"tools/list error: {parsed.get('error')}")
        return [str(tool["name"]) for tool in parsed["result"].get("tools", [])]

    def post_tool(self, name: str, arguments: dict[str, Any]) -> httpx.Response:
        require(self.session_id is not None, "MCP session is not initialized")
        return self._client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
            headers={"Mcp-Session-Id": self.session_id},
        )

    def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        response = self.post_tool(name, arguments)
        if response.status_code != 200:
            raise DemoStepFailed(
                f"Tool {name} returned HTTP {response.status_code}: {response.text[:200]}"
            )
        parsed = parse_mcp_response(response.text)
        if "error" in parsed:
            raise DemoStepFailed(f"Tool {name} JSON-RPC error: {parsed['error']}")
        result = parsed.get("result", {})
        if isinstance(result, dict) and result.get("isError"):
            raise DemoStepFailed(f"Tool {name} returned isError: {result}")
        return extract_tool_value(result)


def password_grant_token(
    client: httpx.Client,
    issuer_url: str,
    client_id: str,
    username: str,
    password: str,
) -> str:
    token_url = f"{issuer_url.rstrip('/')}/protocol/openid-connect/token"
    response = client.post(
        token_url,
        data={
            "grant_type": "password",
            "client_id": client_id,
            "username": username,
            "password": password,
        },
    )
    if response.status_code != 200:
        raise DemoStepFailed(
            f"Keycloak password grant failed for {username} with {response.status_code}"
        )
    token = response.json().get("access_token")
    if not token:
        raise DemoStepFailed(f"Keycloak returned no access_token for {username}")
    return str(token)


def _step(number: int, total: int, title: str) -> None:
    print(f"[{number}/{total}] {title}")


def run_demo(args: argparse.Namespace) -> int:
    base_url = args.base_url.rstrip("/")
    issuer_url = args.issuer_url.rstrip("/")
    print(f"MCP base URL: {base_url}")
    print(f"Keycloak issuer: {issuer_url}")

    total_steps = 7
    http = httpx.Client(timeout=20.0)
    clients: list[McpClient] = []
    try:
        # 1. Health and discovery ------------------------------------------------
        _step(1, total_steps, "Health, OAuth discovery, and unauthenticated challenge")
        health = http.get(f"{base_url}/health")
        require(health.status_code == 200, f"/health returned {health.status_code}: {health.text}")
        health_body = health.json()
        require(health_body.get("status") == "healthy", f"Unhealthy server: {health_body}")
        require(health_body.get("checks") == {"postgres": "ok", "redis": "ok"}, f"Checks: {health_body}")
        print("  health: postgres=ok redis=ok")

        metadata = http.get(f"{base_url}/.well-known/oauth-protected-resource/mcp")
        require(metadata.status_code == 200, f"discovery returned {metadata.status_code}")
        metadata_body = metadata.json()
        require(bool(metadata_body.get("resource")), "discovery missing resource")
        require(
            any(issuer_url in str(server) for server in metadata_body.get("authorization_servers", [])),
            "discovery missing authorization server",
        )
        print(f"  discovery resource: {metadata_body['resource']}")

        challenge = http.post(
            f"{base_url}/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "phase9-demo-unauth", "version": "1.0"},
                },
            },
        )
        require(challenge.status_code == 401, f"missing token returned {challenge.status_code}")
        www_auth = challenge.headers.get("www-authenticate", "")
        require("Bearer" in www_auth and "resource_metadata=" in www_auth, "bad WWW-Authenticate")
        print("  unauthenticated /mcp: 401 with WWW-Authenticate")

        # 2. Tokens and MCP sessions --------------------------------------------
        _step(2, total_steps, "Two tenant logins, MCP sessions, and tool discovery")
        token_a = args.token_a or password_grant_token(
            http, issuer_url, args.client_id, args.user_a, args.password_a
        )
        token_b = args.token_b or password_grant_token(
            http, issuer_url, args.client_id, args.user_b, args.password_b
        )
        admin_token = args.admin_token or token_b
        sub_a = str(decode_jwt_payload(token_a).get("sub", ""))
        require(bool(sub_a), "Tenant A token has no sub claim")

        client_a = McpClient(base_url, token_a)
        client_b = McpClient(base_url, token_b)
        clients.extend([client_a, client_b])
        client_a.initialize()
        client_b.initialize()
        tools = client_a.list_tools()
        expected_tools = {
            "ping",
            "create_note",
            "list_notes",
            "get_note",
            "delete_note",
            "add_task",
            "list_tasks",
            "complete_task",
            "get_my_activity",
        }
        missing = expected_tools - set(tools)
        require(not missing, f"Missing tools: {sorted(missing)}")
        print(f"  tools: {', '.join(tools)}")

        # 3. Tenant data and isolation ------------------------------------------
        _step(3, total_steps, "Tenant CRUD and cross-tenant isolation attempts")
        marker = uuid.uuid4().hex[:8]
        a_note_title = f"demo-a-note-{marker}"
        b_note_title = f"demo-b-note-{marker}"
        a_task_title = f"demo-a-task-{marker}"
        b_task_title = f"demo-b-task-{marker}"

        a_note = client_a.call_tool(
            "create_note", {"title": a_note_title, "content": f"private A {marker}"}
        )
        a_task = client_a.call_tool(
            "add_task", {"title": a_task_title, "due_date": "2026-12-31"}
        )
        b_note = client_b.call_tool(
            "create_note", {"title": b_note_title, "content": f"private B {marker}"}
        )
        b_task = client_b.call_tool(
            "add_task", {"title": b_task_title, "due_date": "2026-12-31"}
        )
        require(isinstance(a_note, dict) and a_note.get("id"), f"create_note A: {a_note!r}")
        require(isinstance(a_task, dict) and a_task.get("id"), f"add_task A: {a_task!r}")
        require(isinstance(b_note, dict) and b_note.get("id"), f"create_note B: {b_note!r}")
        require(isinstance(b_task, dict) and b_task.get("id"), f"add_task B: {b_task!r}")

        cross_note = client_b.call_tool("get_note", {"id": a_note["id"]})
        require(cross_note == "Not found", f"Tenant B read Tenant A note: {cross_note!r}")
        cross_delete = client_b.call_tool("delete_note", {"id": a_note["id"]})
        require(cross_delete == "Not found", f"Tenant B deleted Tenant A note: {cross_delete!r}")
        cross_complete = client_b.call_tool("complete_task", {"id": a_task["id"]})
        require(cross_complete == "Not found", f"Tenant B completed Tenant A task: {cross_complete!r}")

        a_note_check = client_a.call_tool("get_note", {"id": a_note["id"]})
        require(
            isinstance(a_note_check, dict) and a_note_check.get("title") == a_note_title,
            f"Tenant A note was mutated: {a_note_check!r}",
        )
        a_notes = client_a.call_tool("list_notes", {"limit": 100})
        b_notes = client_b.call_tool("list_notes", {"limit": 100})
        a_note_ids = {item["id"] for item in a_notes}
        b_note_ids = {item["id"] for item in b_notes}
        require(a_note["id"] in a_note_ids and b_note["id"] not in a_note_ids, "Tenant A note list leak")
        require(b_note["id"] in b_note_ids and a_note["id"] not in b_note_ids, "Tenant B note list leak")

        a_tasks = client_a.call_tool("list_tasks", {"limit": 100})
        a_task_ids = {item["id"]: item for item in a_tasks}
        require(
            a_task["id"] in a_task_ids and a_task_ids[a_task["id"]]["status"] == "open",
            "Tenant A task changed by Tenant B",
        )
        print("  cross-tenant get/delete/complete returned 'Not found'; lists stayed isolated")

        # 4. Audit visibility ---------------------------------------------------
        _step(4, total_steps, "Per-user audit activity via get_my_activity")
        activity = client_a.call_tool("get_my_activity", {"limit": 20})
        require(isinstance(activity, list) and activity, f"get_my_activity returned {activity!r}")
        tool_names = {row.get("tool_name") for row in activity if isinstance(row, dict)}
        require("create_note" in tool_names, f"create_note missing from activity: {activity!r}")
        print(f"  get_my_activity returned {len(activity)} recent rows")

        # 5. Admin operations ---------------------------------------------------
        _step(5, total_steps, "Admin user/audit inspection and account control")
        admin_http = httpx.Client(
            base_url=base_url,
            timeout=20.0,
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        try:
            listed = admin_http.get("/admin/users", params={"search": sub_a})
            require(listed.status_code == 200, f"/admin/users returned {listed.status_code}: {listed.text}")
            users = listed.json().get("users", [])
            matching = [user for user in users if user.get("external_id") == sub_a]
            require(len(matching) == 1, f"Admin user search did not find Tenant A: {users!r}")
            a_user_id = matching[0]["id"]

            detail = admin_http.get(f"/admin/users/{a_user_id}")
            require(detail.status_code == 200, f"/admin/users/{{id}} returned {detail.status_code}")
            print(f"  admin listed Tenant A user {a_user_id}")

            audit = admin_http.get(
                "/admin/audit",
                params={"user_id": a_user_id, "limit": 20},
            )
            require(audit.status_code == 200, f"/admin/audit returned {audit.status_code}")
            audit_body = audit.json()
            require(audit_body.get("total", 0) >= 1, f"Admin audit empty: {audit_body!r}")
            print(f"  admin audit rows for Tenant A: {audit_body['total']}")

            if args.skip_admin_mutations:
                print("  admin disable/enable/revoke skipped (--skip-admin-mutations)")
            else:
                disabled = admin_http.post(f"/admin/users/{a_user_id}/disable")
                require(
                    disabled.status_code == 200,
                    f"disable returned {disabled.status_code}: {disabled.text}",
                )
                disabled_body = disabled.json()
                require(disabled_body.get("disabled") is True, f"disable body: {disabled_body!r}")
                print(
                    "  disable:",
                    f"disabled={disabled_body.get('disabled')}",
                    f"tokens_revoked={disabled_body.get('tokens_revoked')}",
                    f"sessions_revoked={disabled_body.get('sessions_revoked')}",
                )

                blocked = client_a.post_tool("ping", {})
                require(blocked.status_code == 403, f"Disabled tenant call returned {blocked.status_code}")
                require(_json_error(blocked).get("error") == "forbidden", "disabled error body mismatch")
                print("  disabled Tenant A next request: 403 forbidden")

                enabled = admin_http.post(f"/admin/users/{a_user_id}/enable")
                require(
                    enabled.status_code == 200,
                    f"enable returned {enabled.status_code}: {enabled.text}",
                )
                require(enabled.json().get("user", {}).get("is_active") is True, "enable did not reactivate")
                require(enabled.json().get("disabled") is False, "enable response disabled flag")

                client_a.initialize()
                pong = client_a.call_tool("ping", {})
                require(pong == "pong", f"Re-enabled Tenant A ping returned {pong!r}")
                print("  enabled Tenant A and verified a new MCP session")

                revoked = admin_http.post(f"/admin/users/{a_user_id}/revoke")
                require(
                    revoked.status_code == 200,
                    f"revoke returned {revoked.status_code}: {revoked.text}",
                )
                revoke_body = revoked.json()
                print(
                    "  revoke:",
                    f"tokens_revoked={revoke_body.get('tokens_revoked')}",
                    f"sessions_revoked={revoke_body.get('sessions_revoked')}",
                )

                client_a.initialize()
                pong_after_revoke = client_a.call_tool("ping", {})
                require(pong_after_revoke == "pong", "Revoked account should remain active")
                print("  revoked sessions/tokens without disabling the account")
        finally:
            admin_http.close()

        # 6. Metrics ------------------------------------------------------------
        _step(6, total_steps, "Prometheus metrics")
        if args.skip_metrics:
            print("  /metrics check skipped (--skip-metrics)")
        else:
            metrics = http.get(f"{base_url}/metrics")
            require(metrics.status_code == 200, f"/metrics returned {metrics.status_code}")
            require("mcp_requests_total" in metrics.text, "/metrics missing mcp_requests_total")
            print("  /metrics exposes mcp_requests_total")

        # 7. Summary ------------------------------------------------------------
        _step(7, total_steps, "Demo complete")
        print("DEMO PASSED")
        return 0
    except (DemoFailure, httpx.HTTPError, ValueError) as exc:
        print(f"DEMO FAILED: {exc}")
        return 1
    finally:
        for client in clients:
            client.close()
        http.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the Phase 9 end-to-end MCP demo.")
    parser.add_argument(
        "--base-url",
        default=os.getenv("DEMO_BASE_URL", os.getenv("MCP_RESOURCE_URL", "http://127.0.0.1:8000")),
    )
    parser.add_argument(
        "--issuer-url",
        default=os.getenv("AUTH_ISSUER_URL", "http://localhost:8080/realms/mcp"),
    )
    parser.add_argument("--client-id", default=os.getenv("DEMO_CLIENT_ID", "mcp-inspector"))
    parser.add_argument("--user-a", default=os.getenv("DEMO_USER_A", "ali"))
    parser.add_argument("--password-a", default=os.getenv("DEMO_PASSWORD_A", "password123"))
    parser.add_argument("--user-b", default=os.getenv("DEMO_USER_B", "sara"))
    parser.add_argument("--password-b", default=os.getenv("DEMO_PASSWORD_B", "password123"))
    parser.add_argument("--token-a", default=os.getenv("DEMO_TOKEN_A", ""))
    parser.add_argument("--token-b", default=os.getenv("DEMO_TOKEN_B", ""))
    parser.add_argument("--admin-token", default=os.getenv("DEMO_ADMIN_TOKEN", ""))
    parser.add_argument(
        "--skip-admin-mutations",
        action="store_true",
        help="Only inspect admin endpoints; do not disable/enable/revoke users",
    )
    parser.add_argument(
        "--skip-metrics",
        action="store_true",
        help="Skip GET /metrics (useful when the server only allows internal scrapers)",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    return run_demo(args)


if __name__ == "__main__":
    raise SystemExit(main())
