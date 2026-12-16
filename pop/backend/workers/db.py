"""Safe asynchronous SQLAlchemy session lifecycle helpers for synchronous Celery workers."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from typing import TypeVar

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import app.models  # noqa: F401  # Ensure all ORM mappers are registered in standalone workers
from app.core.config import settings

T = TypeVar("T")

_worker_db_url_override: ContextVar[str | None] = ContextVar("worker_db_url_override", default=None)


def set_worker_database_url_override(db_url: str | None) -> None:
    """Override the worker database URL (used by isolated pop_test_db integration tests)."""
    _worker_db_url_override.set(db_url)


def get_worker_database_url() -> str:
    """Resolve database URL for Celery worker task execution."""
    override = _worker_db_url_override.get()
    return override if override else settings.DATABASE_URL


def run_with_worker_db(coro_fn: Callable[[AsyncSession], Awaitable[T]]) -> T:
    """Execute an async database operation with clean engine creation, commit/rollback, and disposal.

    Uses `NullPool` and disposes the engine before exiting so Celery worker processes never leak
    connections or bind pooled connections across closed event loops.
    """
    target_url = get_worker_database_url()

    async def _execute() -> T:
        engine = create_async_engine(target_url, poolclass=NullPool, future=True)
        session_factory = async_sessionmaker(
            bind=engine,
            class_=AsyncSession,
            expire_on_commit=False,
            autocommit=False,
            autoflush=False,
        )
        try:
            async with session_factory() as session:
                try:
                    result = await coro_fn(session)
                    await session.commit()
                    return result
                except Exception:
                    await session.rollback()
                    raise
        finally:
            await engine.dispose()

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_execute())

    # Running inside an active event loop (e.g. eager mode under async FastAPI tests):
    # run in a dedicated short-lived thread with its own event loop.
    with ThreadPoolExecutor(max_workers=1) as executor:
        return executor.submit(asyncio.run, _execute()).result()
