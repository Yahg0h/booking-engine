"""
Integration tests for Professional Locks:
- `lock_professionals` deduplicates and sorts professional IDs deterministically.
- Concurrent cross-professional locking ([A, B] vs [B, A]) never triggers MySQL deadlock (1213).
"""

import asyncio

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.api.v1.services.professional_locks import lock_professionals
from app.database import DATABASE_URL, register_lock_wait_timeout
from tests.conftest import (
    api_login_headers,
    api_register_root,
    setup_org_with_owner,
    unique_name,
)


async def _seed_two_professionals(client) -> tuple[int, int]:
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    org_id = data["org"]["id"]

    engine = create_async_engine(DATABASE_URL, poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    """
                    INSERT INTO professionals (organization_id, name, buffer_time_minutes, is_active)
                    VALUES (:org_id, :n1, 0, TRUE), (:org_id, :n2, 0, TRUE)
                    """
                ),
                {
                    "org_id": org_id,
                    "n1": unique_name("ProfLockA"),
                    "n2": unique_name("ProfLockB"),
                },
            )
            res = await conn.execute(
                text(
                    """
                    SELECT id FROM professionals
                    WHERE organization_id = :org_id
                    ORDER BY id ASC
                    """
                ),
                {"org_id": org_id},
            )
            ids = [int(row[0]) for row in res.all()]
            return ids[0], ids[1]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_lock_professionals_sorts_and_deduplicates_ids(client):
    """
    Verifies that locking professional IDs:
    - Calling with [prof_b, prof_a] (where prof_b > prof_a) locks and returns [prof_a, prof_b].
    - Calling with [prof_a, prof_a] deduplicates and returns [prof_a].
    """
    prof_a, prof_b = await _seed_two_professionals(client)
    assert prof_a < prof_b

    engine = create_async_engine(DATABASE_URL, poolclass=NullPool)
    register_lock_wait_timeout(engine)
    try:
        async with engine.begin() as conn:
            locked_pair = await lock_professionals(conn, [prof_b, prof_a])
            assert locked_pair == [prof_a, prof_b]

            locked_single = await lock_professionals(conn, [prof_a, prof_a])
            assert locked_single == [prof_a]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_concurrent_cross_professional_locks_never_deadlock(client):
    """
    Mandatory Deadlock Test:
    Two concurrent transactions attempt cross-professional reschedules:
    - Tx 1 passes [prof_a, prof_b]
    - Tx 2 passes [prof_b, prof_a]
    Because `lock_professionals` orders IDs deterministically ([prof_a, prof_b]),
    neither transaction ever hits MySQL error 1213 (Deadlock found).
    """
    prof_a, prof_b = await _seed_two_professionals(client)

    engine_1 = create_async_engine(DATABASE_URL, poolclass=NullPool)
    engine_2 = create_async_engine(DATABASE_URL, poolclass=NullPool)
    register_lock_wait_timeout(engine_1)
    register_lock_wait_timeout(engine_2)

    async def tx_forward() -> str:
        async with engine_1.begin() as conn:
            locked = await lock_professionals(conn, [prof_a, prof_b])
            assert locked == [prof_a, prof_b]
            await asyncio.sleep(0.15)
            return "ok"

    async def tx_reverse() -> str:
        async with engine_2.begin() as conn:
            locked = await lock_professionals(conn, [prof_b, prof_a])
            assert locked == [prof_a, prof_b]
            await asyncio.sleep(0.15)
            return "ok"

    try:
        results = await asyncio.gather(
            tx_forward(), tx_reverse(), return_exceptions=True
        )
        for res in results:
            if isinstance(res, OperationalError):
                error_code = res.orig.args[0] if getattr(res.orig, "args", ()) else None
                assert error_code != 1213, f"Unexpected deadlock (1213): {res}"
            else:
                assert res == "ok"
    finally:
        await engine_1.dispose()
        await engine_2.dispose()


@pytest.mark.asyncio
async def test_unordered_cross_professional_locks_control_triggers_deadlock_or_timeout(
    client,
):
    """
    Control test for deadlock prevention:
    When two transactions acquire locks in opposite orders (A -> B vs B -> A)
    synchronized at the midpoint without deterministic sorting, InnoDB detects
    a deadlock (1213) or times out (1205), proving the race scenario is real.
    """
    prof_a, prof_b = await _seed_two_professionals(client)

    engine_1 = create_async_engine(DATABASE_URL, poolclass=NullPool)
    engine_2 = create_async_engine(DATABASE_URL, poolclass=NullPool)
    register_lock_wait_timeout(engine_1)
    register_lock_wait_timeout(engine_2)

    tx1_acquired_first = asyncio.Event()
    tx2_acquired_first = asyncio.Event()

    async def tx_a_then_b():
        async with engine_1.begin() as conn:
            await conn.execute(
                text("SELECT id FROM professionals WHERE id = :id FOR UPDATE"),
                {"id": prof_a},
            )
            tx1_acquired_first.set()
            await tx2_acquired_first.wait()
            await conn.execute(
                text("SELECT id FROM professionals WHERE id = :id FOR UPDATE"),
                {"id": prof_b},
            )

    async def tx_b_then_a():
        async with engine_2.begin() as conn:
            await conn.execute(
                text("SELECT id FROM professionals WHERE id = :id FOR UPDATE"),
                {"id": prof_b},
            )
            tx2_acquired_first.set()
            await tx1_acquired_first.wait()
            await conn.execute(
                text("SELECT id FROM professionals WHERE id = :id FOR UPDATE"),
                {"id": prof_a},
            )

    try:
        results = await asyncio.gather(
            tx_a_then_b(), tx_b_then_a(), return_exceptions=True
        )
        error_codes = [
            res.orig.args[0]
            for res in results
            if isinstance(res, OperationalError) and getattr(res.orig, "args", ())
        ]
        assert 1213 in error_codes, (
            f"Expected InnoDB deadlock error 1213 in unordered control test, got: {results}"
        )
    finally:
        await engine_1.dispose()
        await engine_2.dispose()
