"""
Notes MCP tools.
Exposes private notes CRUD tools to MCP clients.
"""

from typing import Any
import uuid

from mcp.server import MCPServer
from src.mcp_server.notes.repository import NotesRepository
from src.mcp_server.shared.context import get_current_user_id


def register_notes_tools(server: MCPServer) -> None:
    """Register all notes-related tools with the MCP server."""

    @server.tool(
        name="create_note",
        description="Save a private note with a title (1-200 chars) and optional content.",
    )
    async def create_note(title: str, content: str = "") -> dict[str, Any]:
        """Save a new note. Returns the created note ID."""
        if not (1 <= len(title.strip()) <= 200):
            return {"error": "Invalid input: title must be between 1 and 200 characters"}
        if len(content) > 10000:
            return {"error": "Invalid input: content must be at most 10000 characters"}

        return await NotesRepository.create_note(get_current_user_id(), title.strip(), content)

    @server.tool(
        name="list_notes",
        description="List the user's private notes, with optional search text and limit.",
    )
    async def list_notes(
        query: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]] | dict[str, str]:
        """List the user's notes."""
        if query is not None and len(query) > 100:
            return {"error": "Invalid input: query must be at most 100 characters"}

        return await NotesRepository.list_notes(
            get_current_user_id(), query=query, limit=max(1, min(limit, 100))
        )

    @server.tool(
        name="get_note",
        description="Read a single note by its UUID.",
    )
    async def get_note(id: str) -> dict[str, Any] | str:
        """Read one note by ID. Returns 'Not found' if missing or unowned."""
        try:
            uuid.UUID(str(id))
        except (ValueError, AttributeError):
            return "Not found"

        note = await NotesRepository.get_note(get_current_user_id(), id)
        return note if note is not None else "Not found"

    @server.tool(
        name="delete_note",
        description="Delete a single note by its UUID.",
    )
    async def delete_note(id: str) -> dict[str, Any] | str:
        """Delete one note by ID. Returns confirmation or 'Not found'."""
        try:
            uuid.UUID(str(id))
        except (ValueError, AttributeError):
            return "Not found"

        deleted = await NotesRepository.delete_note(get_current_user_id(), id)
        return {"deleted": True} if deleted else "Not found"
