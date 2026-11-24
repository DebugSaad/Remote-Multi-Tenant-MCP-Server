"""
Tasks MCP tools.
Exposes private task tracking tools to MCP clients.
"""

from datetime import date
from typing import Any
import uuid

from mcp.server import MCPServer
from src.mcp_server.shared.context import get_current_user_id
from src.mcp_server.tasks.repository import TasksRepository


def register_tasks_tools(server: MCPServer) -> None:
    """Register all task-related tools with the MCP server."""

    @server.tool(
        name="add_task",
        description="Track a task with a title (1-200 chars) and optional due date (YYYY-MM-DD). Does not send reminders.",
    )
    async def add_task(title: str, due_date: str | None = None) -> dict[str, Any]:
        """Add a task. Returns the created task ID."""
        if not (1 <= len(title.strip()) <= 200):
            return {"error": "Invalid input: title must be between 1 and 200 characters"}

        if due_date:
            try:
                date.fromisoformat(due_date)
            except ValueError:
                return {"error": "Invalid input: due_date must be in YYYY-MM-DD format"}

        return await TasksRepository.add_task(get_current_user_id(), title.strip(), due_date=due_date)

    @server.tool(
        name="list_tasks",
        description="List the user's tasks, optionally filtered by status ('open' or 'done') and limit.",
    )
    async def list_tasks(
        status: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]] | dict[str, str]:
        """List tasks."""
        if status and status not in ("open", "done"):
            return {"error": "Invalid input: status must be 'open' or 'done'"}

        return await TasksRepository.list_tasks(
            get_current_user_id(), status=status, limit=max(1, min(limit, 100))
        )

    @server.tool(
        name="complete_task",
        description="Mark a task as done by its UUID.",
    )
    async def complete_task(id: str) -> dict[str, Any] | str:
        """Mark a task done. Returns updated status or 'Not found'."""
        try:
            uuid.UUID(str(id))
        except (ValueError, AttributeError):
            return "Not found"

        result = await TasksRepository.complete_task(get_current_user_id(), id)
        return result if result is not None else "Not found"
