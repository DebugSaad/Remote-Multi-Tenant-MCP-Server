"""
Dedicated admin database pool.

Normal tenant traffic connects as ``app_user`` and is forced through Row-Level
Security. Administrative reads must not weaken those policies, so this module
keeps a second, small pool connected as ``app_admin``. The role has only the
grants it needs: SELECT on ``users`` and ``audit_log`` plus UPDATE on
``users.is_active``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import logging
from typing import Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from src.mcp_server.config import settings

logger = logging.getLogger(__name__)

_admin_engine: Optional[AsyncEngine] = None
_admin_session_factory: Optional[async_sessionmaker[AsyncSession]] = None


class AdminDatabaseUnavailable(RuntimeError):
    """Raised when the dedicated admin database pool is not configured."""


def init_admin_db() -> AsyncEngine:
    """Create the admin engine lazily, with a deliberately small pool."""
    global _admin_engine, _admin_session_factory
    if _admin_engine is not None:
        return _admin_engine

    if not settings.admin_database_url:
        raise AdminDatabaseUnavailable("ADMIN_DATABASE_URL is not configured")

    logger.info("Initializing dedicated admin database pool.")
    _admin_engine = create_async_engine(
        settings.admin_database_url,
        echo=False,
        pool_pre_ping=True,
        pool_size=2,
        max_overflow=1,
    )
    _admin_session_factory = async_sessionmaker(
        bind=_admin_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autocommit=False,
        autoflush=False,
    )
    return _admin_engine


def get_admin_session_factory() -> async_sessionmaker[AsyncSession]:
    """Return the admin session factory, creating it on first use."""
    if _admin_session_factory is None:
        init_admin_db()
    assert _admin_session_factory is not None
    return _admin_session_factory


async def close_admin_db() -> None:
    """Dispose the admin pool on application shutdown."""
    global _admin_engine, _admin_session_factory
    if _admin_engine is None:
        return
    logger.info("Closing dedicated admin database pool.")
    await _admin_engine.dispose()
    _admin_engine = None
    _admin_session_factory = None


@asynccontextmanager
async def get_admin_transaction() -> AsyncIterator[AsyncSession]:
    """Yield one admin-pool session inside a single transaction."""
    factory = get_admin_session_factory()
    async with factory() as session:
        async with session.begin():
            yield session


async def admin_ping() -> bool:
    """Return True when the admin pool can answer a trivial query."""
    async with get_admin_transaction() as session:
        await session.execute(text("SELECT 1"))
    return True
