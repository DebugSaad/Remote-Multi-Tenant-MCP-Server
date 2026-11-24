"""
Tasks service (re-exported from repository for backwards compatibility).
"""

from src.mcp_server.tasks.repository import TasksRepository, TasksService

__all__ = ["TasksRepository", "TasksService"]
