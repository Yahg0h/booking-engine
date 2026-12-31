"""
Integration tests for Session Timeout in Engine:
- Session-level `innodb_lock_wait_timeout = 2` on main async engine and worker engines.
- End-to-end verification that lock contention raises MySQL error 1205 in ~2 seconds.
"""

import asyncio
import time

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.database import DATABASE_URL, engine, register_lock_wait_timeout
from tests.conftest import (
    api_login_headers,
    api_register_root,
    setup_org_with_owner,
    unique_name,
)


@pytest.mark.asyncio
async def test_main_engine_sets_innodb_lock_wait_timeout_to_2():
    """Verifies that new physical connections from the main engine have a timeout of 2."""
    async with engine.connect() as conn:
        result = await conn.execute(text("SELECT @@SESSION.innodb_lock_wait_timeout"))
        timeout_val = result.scalar()

    assert timeout_val == 2


@pytest.mark.asyncio
async def test_worker_engine_sets_innodb_lock_wait_timeout_to_2():
    """Verifies that worker engines using NullPool and register_lock_wait_timeout use a timeout of 2."""
    worker_engine = create_async_engine(DATABASE_URL, poolclass=NullPool)
    register_lock_wait_timeout(worker_engine)
    try:
        async with worker_engine.connect() as conn:
            result = await conn.execute(
                text("SELECT @@SESSION.innodb_lock_wait_timeout")
            )
            timeout_val = result.scalar()

        assert timeout_val == 2
    finally:
        await worker_engine.dispose()


@pytest.mark.asyncio
async def test_concurrent_for_update_fails_with_1205_around_2_seconds(client):
    """
    When connection A holds FOR UPDATE on a professional row,
    connection B attempting FOR UPDATE fails with MySQL error 1205 in ~2s (not 50s).
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    org_id = data["org"]["id"]

    engine_a = create_async_engine(DATABASE_URL, poolclass=NullPool)
    engine_b = create_async_engine(DATABASE_URL, poolclass=NullPool)
    register_lock_wait_timeout(engine_a)
    register_lock_wait_timeout(engine_b)

    try:
        async with engine_a.begin() as conn:
            await conn.execute(
                text(
                    """
                    INSERT INTO professionals (organization_id, name, buffer_time_minutes, is_active)
                    VALUES (:org_id, :name, 0, TRUE)
                    """
                ),
                {"org_id": org_id, "name": unique_name("LockTimeoutProf")},
            )
            prof_id = (
                await conn.execute(
                    text(
                        "SELECT id FROM professionals WHERE organization_id = :org_id ORDER BY id DESC LIMIT 1"
                    ),
                    {"org_id": org_id},
                )
            ).scalar()

        lock_acquired_by_a = asyncio.Event()
        release_a = asyncio.Event()

        async def hold_lock():
            async with engine_a.begin() as conn_a:
                await conn_a.execute(
                    text("SELECT id FROM professionals WHERE id = :id FOR UPDATE"),
                    {"id": prof_id},
                )
                lock_acquired_by_a.set()
                await release_a.wait()

        holder_task = asyncio.create_task(hold_lock())
        await lock_acquired_by_a.wait()

        start_time = time.monotonic()
        with pytest.raises(OperationalError) as exc_info:
            async with engine_b.begin() as conn_b:
                await conn_b.execute(
                    text("SELECT id FROM professionals WHERE id = :id FOR UPDATE"),
                    {"id": prof_id},
                )
        elapsed = time.monotonic() - start_time

        release_a.set()
        await holder_task

        assert exc_info.value.orig.args[0] == 1205
        assert 1.5 <= elapsed < 5.0
    finally:
        await engine_a.dispose()
        await engine_b.dispose()
