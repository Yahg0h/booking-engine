"""
Celery tasks for Transactional Outbox processing and periodic sweeping.
"""

import asyncio
from typing import Any

from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.api.v1.services.outbox_service import (
    process_single_outbox_event,
    sweep_outbox_events,
)
from app.database import DATABASE_URL, register_lock_wait_timeout
from app.worker.celery_app import celery_app


async def _run_process_event(event_id: int) -> dict[str, Any]:
    worker_engine = create_async_engine(DATABASE_URL, poolclass=NullPool)
    register_lock_wait_timeout(worker_engine)
    try:
        return await process_single_outbox_event(event_id, db_engine=worker_engine)
    finally:
        await worker_engine.dispose()


async def _run_sweeper() -> dict[str, int]:
    worker_engine = create_async_engine(DATABASE_URL, poolclass=NullPool)
    register_lock_wait_timeout(worker_engine)
    try:
        return await sweep_outbox_events(db_engine=worker_engine)
    finally:
        await worker_engine.dispose()


@celery_app.task(
    name="app.worker.tasks.outbox_tasks.process_outbox_event",
    max_retries=0,
)
def process_outbox_event(event_id: int) -> dict[str, Any]:
    """
    Processes a single outbox event using DB-managed retries (`max_retries=0`).

    Args:
        event_id: The ID of the outbox event to process

    Returns:
        dict[str, Any]: Execution result dictionary from `process_single_outbox_event`
    """
    result = asyncio.run(_run_process_event(event_id))
    if result.get("status") == "RETRY_SCHEDULED":
        process_outbox_event.apply_async(
            args=[event_id],
            countdown=int(result["countdown"]),
        )
    return result


@celery_app.task(name="app.worker.tasks.outbox_tasks.sweep_outbox_events_task")
def sweep_outbox_events_task() -> dict[str, int]:
    """
    Periodic Celery Beat task (every 30s) that recovers crashed and undispatched outbox events.

    Returns:
        dict[str, int]: Summary counts of rescued and dispatched events
    """
    return asyncio.run(_run_sweeper())
