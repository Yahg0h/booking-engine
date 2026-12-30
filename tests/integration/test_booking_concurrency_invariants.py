"""
Tests for Booking Concurrency, Slot Integrity, and Outbox Guarantees:
- 15.1: `uq_prof_active_slot` blocks duplicate SCHEDULED or COMPLETED rows (1062),
  allows unlimited CANCELLED and NO_SHOW rows, blocks reopening when occupied (1062),
  and allows reopening CANCELLED -> SCHEDULED when the slot becomes free.
- 15.2: Row-lock contention on a professional causes POST /v1/appointments to fail
  with HTTP 409 (`translate_db_conflict` message) in ~2s (`innodb_lock_wait_timeout = 2`).
- 15.3: Explicit route-level verification that MySQL 1062 on `uq_prof_active_slot`
  translates via `translate_db_conflict` to HTTP 409 Conflict (never 500).
- 15.4: Outbox worker claim race (synchronized via asyncio.Event) and 5 consecutive
  failures following exponential backoff (10s, 30s, 90s, 270s) before marking FAILED.
"""

import asyncio
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

import app.database as db_module
from app.api.v1.routes import appointments as appointments_route
from app.api.v1.services.outbox_service import (
    EVENT_APPOINTMENT_SLOT_RELEASED,
    insert_outbox_event,
    process_single_outbox_event,
)
from app.database import (
    DATABASE_URL,
    DEFAULT_INNODB_LOCK_WAIT_TIMEOUT,
    register_lock_wait_timeout,
)
from tests.conftest import (
    api_login_headers,
    api_register_root,
)
from tests.integration.helpers import (
    search_procedure_as_dict,
    search_professional_as_dict,
    setup_appointment_prerequisites,
)

DB_CONFLICT_DETAIL = "This time slot is currently unavailable due to a concurrent update. Please try again."


@pytest.mark.asyncio
async def test_constraint_blocks_duplicate_active_slots_allows_history_and_reopen_when_free(client):
    """
    Criterion 15.1:
    - Duplicate SCHEDULED or COMPLETED in the same (professional_id, start_at) fails with 1062.
    - Multiple CANCELLED and NO_SHOW rows in the same slot succeed.
    - Reopening CANCELLED -> SCHEDULED fails with 1062 while occupied, and succeeds once freed.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    setup = await setup_appointment_prerequisites(client, root_headers)

    slot_start = (
        datetime.now(timezone.utc)
        .replace(hour=10, minute=0, second=0, microsecond=0, tzinfo=None)
        + timedelta(days=40)
    )
    slot_end = slot_start + timedelta(minutes=30)

    insert_sql = text(
        """
        INSERT INTO appointments (
            organization_id, customer_id, professional_id, procedure_id,
            start_at, end_at, status
        )
        VALUES (
            :org_id, :cust_id, :prof_id, :proc_id,
            :start_at, :end_at, :status
        )
        """
    )
    params = {
        "org_id": setup["org_id"],
        "cust_id": setup["cust_id"],
        "prof_id": setup["prof_id"],
        "proc_id": setup["proc_id"],
        "start_at": slot_start,
        "end_at": slot_end,
    }

    # 1. Insert COMPLETED row -> active_slot is populated
    async with db_module.engine.begin() as conn:
        await conn.execute(insert_sql, {**params, "status": "COMPLETED"})
        completed_id = int((await conn.execute(text("SELECT LAST_INSERT_ID()"))).scalar())

    # 2. Inserting SCHEDULED in the same slot as COMPLETED must fail with 1062
    with pytest.raises(IntegrityError) as exc_sched_vs_comp:
        async with db_module.engine.begin() as conn:
            await conn.execute(insert_sql, {**params, "status": "SCHEDULED"})
    assert exc_sched_vs_comp.value.orig.args[0] == 1062

    # 3. Inserting a second COMPLETED in the same slot must also fail with 1062
    with pytest.raises(IntegrityError) as exc_comp_vs_comp:
        async with db_module.engine.begin() as conn:
            await conn.execute(insert_sql, {**params, "status": "COMPLETED"})
    assert exc_comp_vs_comp.value.orig.args[0] == 1062

    # 4. Cancel COMPLETED row -> active_slot becomes NULL; multiple CANCELLED and NO_SHOW succeed
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text("UPDATE appointments SET status = 'CANCELLED' WHERE id = :id"),
            {"id": completed_id},
        )
        await conn.execute(insert_sql, {**params, "status": "CANCELLED"})
        await conn.execute(insert_sql, {**params, "status": "NO_SHOW"})
        await conn.execute(insert_sql, {**params, "status": "NO_SHOW"})
        await conn.execute(insert_sql, {**params, "status": "SCHEDULED"})
        active_sched_id = int((await conn.execute(text("SELECT LAST_INSERT_ID()"))).scalar())

    # 5. Reopening `completed_id` (CANCELLED -> SCHEDULED) while occupied fails with 1062
    with pytest.raises(IntegrityError) as exc_reopen:
        async with db_module.engine.begin() as conn:
            await conn.execute(
                text("UPDATE appointments SET status = 'SCHEDULED' WHERE id = :id"),
                {"id": completed_id},
            )
    assert exc_reopen.value.orig.args[0] == 1062

    # 6. Once `active_sched_id` is cancelled, reopening `completed_id` -> SCHEDULED succeeds
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text("UPDATE appointments SET status = 'CANCELLED' WHERE id = :id"),
            {"id": active_sched_id},
        )
        await conn.execute(
            text("UPDATE appointments SET status = 'SCHEDULED' WHERE id = :id"),
            {"id": completed_id},
        )
        reopened_row = (
            await conn.execute(
                text("SELECT status, active_slot FROM appointments WHERE id = :id"),
                {"id": completed_id},
            )
        ).mappings().one()

    assert reopened_row["status"] == "SCHEDULED"
    assert reopened_row["active_slot"] == slot_start


@pytest.mark.asyncio
async def test_lock_contention_returns_409_in_approximately_2_seconds(client):
    """
    Criterion 15.2: Holding FOR UPDATE on the professional row in a separate transaction
    causes POST /v1/appointments on that professional to fail with HTTP 409 (from 1205
    via `translate_db_conflict`) in ~2s, not 50s.
    """
    assert DEFAULT_INNODB_LOCK_WAIT_TIMEOUT == 2

    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    setup = await setup_appointment_prerequisites(client, root_headers)

    target_start = (
        datetime.now(timezone.utc)
        .replace(hour=11, minute=0, second=0, microsecond=0, tzinfo=None)
        + timedelta(days=41)
    )

    holder_engine = create_async_engine(DATABASE_URL, poolclass=NullPool)
    register_lock_wait_timeout(holder_engine)

    lock_ready = asyncio.Event()
    release_lock = asyncio.Event()

    async def hold_prof_row():
        async with holder_engine.begin() as conn:
            await conn.execute(
                text("SELECT id FROM professionals WHERE id = :id FOR UPDATE"),
                {"id": setup["prof_id"]},
            )
            lock_ready.set()
            await release_lock.wait()

    holder_task = asyncio.create_task(hold_prof_row())
    await asyncio.wait_for(lock_ready.wait(), timeout=5.0)

    try:
        t0 = time.monotonic()
        with (
            patch.object(appointments_route, "search_procedure_by_id", new=search_procedure_as_dict),
            patch.object(appointments_route, "search_professional_by_id", new=search_professional_as_dict),
        ):
            resp = await client.post(
                "/v1/appointments",
                json={
                    "organization_id": setup["org_id"],
                    "customer_id": setup["cust_id"],
                    "professional_id": setup["prof_id"],
                    "procedure_id": setup["proc_id"],
                    "start_at": target_start.isoformat(),
                    "status": "SCHEDULED",
                },
                headers=setup["owner_headers"],
            )
        elapsed = time.monotonic() - t0

        assert resp.status_code == 409
        assert resp.json()["detail"] == DB_CONFLICT_DETAIL
        assert 1.5 <= elapsed < 5.0
    finally:
        release_lock.set()
        await holder_task
        await holder_engine.dispose()


@pytest.mark.asyncio
async def test_route_translates_1062_duplicate_entry_to_409(client):
    """
    Criterion 15.3: Explicit route-level verification that hitting MySQL 1062 on
    `uq_prof_active_slot` (bypassing availability_service) translates via
    `translate_db_conflict` into HTTP 409 Conflict instead of 500.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    setup = await setup_appointment_prerequisites(client, root_headers)

    target_start = (
        datetime.now(timezone.utc)
        .replace(hour=14, minute=0, second=0, microsecond=0, tzinfo=None)
        + timedelta(days=42)
    )

    with (
        patch.object(appointments_route, "search_procedure_by_id", new=search_procedure_as_dict),
        patch.object(appointments_route, "search_professional_by_id", new=search_professional_as_dict),
    ):
        first = await client.post(
            "/v1/appointments",
            json={
                "organization_id": setup["org_id"],
                "customer_id": setup["cust_id"],
                "professional_id": setup["prof_id"],
                "procedure_id": setup["proc_id"],
                "start_at": target_start.isoformat(),
                "status": "SCHEDULED",
            },
            headers=setup["owner_headers"],
        )
        assert first.status_code == 201

        # Patch availability_service at its defining module (imported dynamically inside create_slot_atomically)
        # so execution proceeds past availability check directly into INSERT and triggers MySQL 1062.
        mock_avail = AsyncMock(return_value=[target_start])
        with patch(
            "app.api.v1.services.availability_service.availability_service",
            new=mock_avail,
        ):
            second = await client.post(
                "/v1/appointments",
                json={
                    "organization_id": setup["org_id"],
                    "customer_id": setup["cust_id"],
                    "professional_id": setup["prof_id"],
                    "procedure_id": setup["proc_id"],
                    "start_at": target_start.isoformat(),
                    "status": "SCHEDULED",
                },
                headers=setup["owner_headers"],
            )

    mock_avail.assert_awaited_once()
    assert second.status_code == 409
    assert second.json()["detail"] == DB_CONFLICT_DETAIL


@pytest.mark.asyncio
async def test_outbox_worker_losing_claim_does_not_execute_action(client):
    """Criterion 15.4 (Part A): Two concurrent claims on one event -> only winner executes."""
    async with db_module.engine.begin() as conn:
        event_id = await insert_outbox_event(
            conn,
            event_type=EVENT_APPOINTMENT_SLOT_RELEASED,
            aggregate_id=15401,
            payload={"appointment_id": 15401},
        )

    runs = 0
    winner_entered = asyncio.Event()

    async def tracked_handler(conn, event_row, now):
        nonlocal runs
        runs += 1
        winner_entered.set()
        await asyncio.sleep(0.15)

    async def worker_1():
        return await process_single_outbox_event(
            event_id, db_engine=db_module.engine, handler_override=tracked_handler
        )

    async def worker_2():
        await asyncio.wait_for(winner_entered.wait(), timeout=5.0)
        return await process_single_outbox_event(
            event_id, db_engine=db_module.engine, handler_override=tracked_handler
        )

    r1, r2 = await asyncio.gather(worker_1(), worker_2())
    assert sorted([r1["status"], r2["status"]]) == ["PROCESSED", "SKIPPED"]
    assert runs == 1


@pytest.mark.asyncio
async def test_outbox_event_failing_5_times_becomes_failed_with_expected_backoff(client):
    """
    Criterion 15.4 (Part B): Five consecutive failures follow backoff (10s, 30s, 90s, 270s)
    and set status=FAILED and retry_count=5 on the 5th attempt.
    """
    async with db_module.engine.begin() as conn:
        event_id = await insert_outbox_event(
            conn,
            event_type=EVENT_APPOINTMENT_SLOT_RELEASED,
            aggregate_id=15402,
            payload={"appointment_id": 15402},
        )

    async def failing_handler(conn, event_row, now):
        raise RuntimeError("Persistent external failure")

    expected_backoffs = {1: 10, 2: 30, 3: 90, 4: 270}
    for attempt in range(1, 5):
        res = await process_single_outbox_event(
            event_id, db_engine=db_module.engine, handler_override=failing_handler
        )
        assert res["status"] == "RETRY_SCHEDULED"
        assert res["retry_count"] == attempt
        assert res["countdown"] == expected_backoffs[attempt]

    final_res = await process_single_outbox_event(
        event_id, db_engine=db_module.engine, handler_override=failing_handler
    )
    assert final_res["status"] == "FAILED"
    assert final_res["retry_count"] == 5

    async with db_module.engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT status, retry_count FROM outbox_events WHERE id = :id"),
                {"id": event_id},
            )
        ).mappings().one()

    assert row["status"] == "FAILED"
    assert int(row["retry_count"]) == 5