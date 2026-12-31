"""
Celery tasks for periodic waitlist offer expiration.
"""

import asyncio

from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.api.v1.services.waitlist_service import expire_overdue_offers
from app.database import DATABASE_URL, register_lock_wait_timeout
from app.worker.celery_app import celery_app


async def _run_with_dedicated_engine() -> dict[str, int]:
    worker_engine = create_async_engine(DATABASE_URL, poolclass=NullPool)
    register_lock_wait_timeout(worker_engine)
    try:
        return await expire_overdue_offers(db_engine=worker_engine)
    finally:
        await worker_engine.dispose()


@celery_app.task(name="app.worker.tasks.waitlist_tasks.expire_overdue_offers_task")
def expire_overdue_offers_task() -> dict[str, int]:
    """
    Synchronous Celery task entrypoint.
    Creates an isolated NullPool AsyncEngine per run and disposes it on exit.
    """
    return asyncio.run(_run_with_dedicated_engine())
