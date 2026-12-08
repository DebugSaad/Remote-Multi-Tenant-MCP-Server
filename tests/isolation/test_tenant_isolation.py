"""
Phase 4 Tenant Isolation Tests.
Verifies end-to-end cross-tenant isolation across notes and tasks tools:
- Two distinct users (A and B) each create notes and tasks.
- Cross-tenant read, update, and delete by ID all return 'Not found' and mutate nothing.
- 'Not found' responses for another tenant's record are identical to a random nonexistent UUID.
- list_notes and list_tasks return only the caller's own rows.
"""

from collections.abc import Iterator
import json
import uuid

import pytest
from starlette.testclient import TestClient

from src.mcp_server.main import create_app
from tests.auth_helper import create_test_token, get_test_token_validator


@pytest.fixture(scope="module")
def app_client() -> Iterator[TestClient]:
    """Module-scoped TestClient with real PostgreSQL and RS256 test validator."""
    validator = get_test_token_validator()
    app = create_app(token_validator=validator)
    with TestClient(app, base_url="http://localhost:8000") as client:
        yield client


def _init_session(client: TestClient, token: str, client_name: str) -> str:
    """Perform MCP initialize + notifications/initialized handshake for a tenant token."""
    headers = {"Authorization": f"Bearer {token}"}
    init_res = client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": client_name, "version": "1.0"},
            },
        },
    )
    assert init_res.status_code == 200
    session_id = init_res.headers["mcp-session-id"]

    ack_res = client.post(
        "/mcp",
        headers={**headers, "mcp-session-id": session_id},
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    assert ack_res.status_code in (200, 202)
    return session_id


def _call_tool_raw(
    client: TestClient,
    token: str,
    session_id: str,
    call_id: int,
    name: str,
    args: dict,
) -> dict:
    """Execute an MCP tool call and return the raw JSON-RPC result payload."""
    res = client.post(
        "/mcp",
        headers={
            "Authorization": f"Bearer {token}",
            "mcp-session-id": session_id,
        },
        json={
            "jsonrpc": "2.0",
            "id": call_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": args},
        },
    )
    assert res.status_code == 200
    lines = res.text.strip().split("\n")
    data_line = next(line for line in lines if line.startswith("data: "))
    return json.loads(data_line[6:])["result"]


def _extract_value(payload: dict):
    """Extract structured or text value from a raw JSON-RPC tool result."""
    if "structuredContent" in payload:
        sc = payload["structuredContent"]
        return sc.get("result", sc)
    return payload["content"][0]["text"]


def test_cross_tenant_isolation_notes_and_tasks(app_client: TestClient) -> None:
    """
    User A and User B each create notes and tasks.
    User A attempts to read, complete, and delete User B's records by ID:
    - Every attempt returns 'Not found' identically to a random UUID.
    - User B's records remain intact and unchanged.
    - list_notes and list_tasks return only the caller's own records.
    """
    run_id = uuid.uuid4().hex[:8]
    token_a = create_test_token(sub=f"iso-user-a-{run_id}", custom_claims={"email": f"a-{run_id}@example.com"})
    token_b = create_test_token(sub=f"iso-user-b-{run_id}", custom_claims={"email": f"b-{run_id}@example.com"})

    session_a = _init_session(app_client, token_a, "tenant-a")
    session_b = _init_session(app_client, token_b, "tenant-b")

    # 1. User A creates a note and a task
    a_note_title = f"A Private Note {run_id}"
    a_task_title = f"A Private Task {run_id}"
    a_note = _extract_value(
        _call_tool_raw(app_client, token_a, session_a, 10, "create_note", {"title": a_note_title, "content": "Secret A"})
    )
    a_task = _extract_value(
        _call_tool_raw(app_client, token_a, session_a, 11, "add_task", {"title": a_task_title, "due_date": "2026-12-15"})
    )

    # 2. User B creates a note and a task
    b_note_title = f"B Private Note {run_id}"
    b_task_title = f"B Private Task {run_id}"
    b_note = _extract_value(
        _call_tool_raw(app_client, token_b, session_b, 20, "create_note", {"title": b_note_title, "content": "Secret B"})
    )
    b_task = _extract_value(
        _call_tool_raw(app_client, token_b, session_b, 21, "add_task", {"title": b_task_title, "due_date": "2026-12-20"})
    )

    b_note_id = b_note["id"]
    b_task_id = b_task["id"]
    random_uuid = str(uuid.uuid4())

    # 3. User A tries to READ User B's note -> identical to random UUID "Not found"
    a_get_b_note = _call_tool_raw(app_client, token_a, session_a, 30, "get_note", {"id": b_note_id})
    a_get_random_note = _call_tool_raw(app_client, token_a, session_a, 31, "get_note", {"id": random_uuid})
    assert _extract_value(a_get_b_note) == "Not found"
    assert a_get_b_note == a_get_random_note

    # 4. User A tries to DELETE User B's note -> identical to random UUID "Not found"
    a_del_b_note = _call_tool_raw(app_client, token_a, session_a, 32, "delete_note", {"id": b_note_id})
    a_del_random_note = _call_tool_raw(app_client, token_a, session_a, 33, "delete_note", {"id": random_uuid})
    assert _extract_value(a_del_b_note) == "Not found"
    assert a_del_b_note == a_del_random_note

    # 5. User A tries to UPDATE (complete) User B's task -> identical to random UUID "Not found"
    a_comp_b_task = _call_tool_raw(app_client, token_a, session_a, 34, "complete_task", {"id": b_task_id})
    a_comp_random_task = _call_tool_raw(app_client, token_a, session_a, 35, "complete_task", {"id": random_uuid})
    assert _extract_value(a_comp_b_task) == "Not found"
    assert a_comp_b_task == a_comp_random_task

    # 6. Verify User B's note still exists and User B's task is still 'open'
    b_note_check = _extract_value(_call_tool_raw(app_client, token_b, session_b, 40, "get_note", {"id": b_note_id}))
    assert b_note_check["title"] == b_note_title
    assert b_note_check["content"] == "Secret B"

    b_tasks_list = _extract_value(_call_tool_raw(app_client, token_b, session_b, 41, "list_tasks", {}))
    b_task_ids = {t["id"]: t for t in b_tasks_list}
    assert b_task_id in b_task_ids
    assert b_task_ids[b_task_id]["status"] == "open"

    # 7. Verify list_notes and list_tasks return ONLY the caller's rows
    a_notes_list = _extract_value(_call_tool_raw(app_client, token_a, session_a, 50, "list_notes", {}))
    b_notes_list = _extract_value(_call_tool_raw(app_client, token_b, session_b, 51, "list_notes", {}))
    assert [n["id"] for n in a_notes_list] == [a_note["id"]]
    assert [n["id"] for n in b_notes_list] == [b_note_id]

    a_tasks_list = _extract_value(_call_tool_raw(app_client, token_a, session_a, 52, "list_tasks", {}))
    assert [t["id"] for t in a_tasks_list] == [a_task["id"]]
    assert [t["id"] for t in b_tasks_list] == [b_task_id]
