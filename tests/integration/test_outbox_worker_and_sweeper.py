"""
Integration tests for Transactional Outbox, Worker, and Sweeper:
- Event inserted in same tx as cancellation/reschedule; rolled back if tx fails.
- `process_outbox_event` has max_retries=0 and no autoretry_for.
- Concurrent workers racing to claim the same event -> only one executes.
- Consecutive failures increment retry_count up to 5 and transition to FAILED.
- Successful processing sets status=PROCESSED and populates processed_at.
- Idempotent handler checks `notified_at` so running twice sends notice only once.
- Post-commit calls `process_outbox_event.delay(event_id)`; lost delay is recovered by sweeper.
- Sweeper rescues stuck PROCESSING (>120s) without incrementing retry_count
  and dispatches stale PENDING (>25s).
"""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import text

import app.database as db_module
from app.api.v1.routes import appointments as appointments_route
from app.api.v1.services.outbox_service import (
    EVENT_APPOINTMENT_SLOT_RELEASED,
    insert_outbox_event,
    process_single_outbox_event,
    sweep_outbox_events,
)
from app.worker.tasks.outbox_tasks import process_outbox_event
from tests.conftest import (
    api_login_headers,
    api_register_root,
    unique_email,
    unique_name,
)
from tests.integration.helpers import (
    search_appointment_as_dict,
    search_procedure_as_dict,
    search_professional_as_dict,
    setup_appointment_prerequisites,
)


def test_process_outbox_event_task_has_zero_celery_autoretry():
    """Verifies that database retry_count governs retries instead of Celery automatic retries."""
    assert process_outbox_event.max_retries == 0
    assert not getattr(process_outbox_event, "autoretry_for", ())


@pytest.mark.asyncio
async def test_outbox_event_created_and_dispatched_on_cancel_and_idempotent_handler(
    client,
):
    """
    - Cancelling an appointment inserts an outbox_events row and calls `.delay(event_id)` post-COMMIT.
    - Processing marks PROCESSED with processed_at and sets waitlist `notified_at`.
    - Re-running the handler on the same event is idempotent and preserves `notified_at`.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    setup = await setup_appointment_prerequisites(client, root_headers)

    slot_start = datetime.now(UTC).replace(
        hour=10, minute=0, second=0, microsecond=0, tzinfo=None
    ) + timedelta(days=24)

    # Book appointment
    with (
        patch.object(
            appointments_route, "search_procedure_by_id", new=search_procedure_as_dict
        ),
        patch.object(
            appointments_route,
            "search_professional_by_id",
            new=search_professional_as_dict,
        ),
    ):
        book_resp = await client.post(
            "/v1/appointments",
            json={
                "organization_id": setup["org_id"],
                "customer_id": setup["cust_id"],
                "professional_id": setup["prof_id"],
                "procedure_id": setup["proc_id"],
                "start_at": slot_start.isoformat(),
                "status": "SCHEDULED",
            },
            headers=setup["owner_headers"],
        )
    assert book_resp.status_code == 201

    async with db_module.engine.connect() as conn:
        appt_id = int(
            (
                await conn.execute(
                    text(
                        """
                        SELECT id FROM appointments
                        WHERE professional_id = :prof_id AND start_at = :slot
                        ORDER BY id DESC LIMIT 1
                        """
                    ),
                    {"prof_id": setup["prof_id"], "slot": slot_start},
                )
            ).scalar()
        )

    # Seed second customer in waitlist so cancellation generates an OFFERED entry
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO customers (organization_id, name, email, phone, is_active)
                VALUES (:org_id, :name, :email, '+5511933332222', TRUE)
                """
            ),
            {
                "org_id": setup["org_id"],
                "name": unique_name("OutboxWL"),
                "email": unique_email(),
            },
        )
        wl_cust_id = int(
            (
                await conn.execute(
                    text(
                        "SELECT id FROM customers WHERE organization_id = :org_id ORDER BY id DESC LIMIT 1"
                    ),
                    {"org_id": setup["org_id"]},
                )
            ).scalar()
        )

    wl_resp = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": setup["prof_id"],
            "customer_id": wl_cust_id,
            "start_at": slot_start.replace(tzinfo=UTC).isoformat(),
        },
        headers=setup["owner_headers"],
    )
    assert wl_resp.status_code == 201
    wl_entry_id = int(wl_resp.json()["id"])

    dispatched_ids: list[int] = []

    with (
        patch.object(
            appointments_route,
            "search_appointment_by_id",
            new=search_appointment_as_dict,
        ),
        patch.object(
            appointments_route, "search_procedure_by_id", new=search_procedure_as_dict
        ),
        patch.object(
            appointments_route,
            "search_professional_by_id",
            new=search_professional_as_dict,
        ),
        patch.object(
            process_outbox_event,
            "delay",
            side_effect=lambda eid: dispatched_ids.append(eid),
        ),
    ):
        del_resp = await client.delete(
            f"/v1/appointments/{appt_id}", headers=setup["owner_headers"]
        )

    assert del_resp.status_code == 200
    assert len(dispatched_ids) == 1
    event_id = dispatched_ids[0]

    # Process the event through the worker.
    res_1 = await process_single_outbox_event(event_id, db_engine=db_module.engine)
    assert res_1["status"] == "PROCESSED"
    assert res_1["retry_count"] == 1

    async with db_module.engine.connect() as conn:
        outbox_row = (
            (
                await conn.execute(
                    text(
                        "SELECT status, processed_at, retry_count FROM outbox_events WHERE id = :id"
                    ),
                    {"id": event_id},
                )
            )
            .mappings()
            .one()
        )
        wl_row_1 = (
            (
                await conn.execute(
                    text("SELECT notified_at FROM waitlist_entries WHERE id = :id"),
                    {"id": wl_entry_id},
                )
            )
            .mappings()
            .one()
        )

    assert outbox_row["status"] == "PROCESSED"
    assert outbox_row["processed_at"] is not None
    assert wl_row_1["notified_at"] is not None
    first_notified_at = wl_row_1["notified_at"]

    # Reprocessing an already PROCESSED event skips cleanly and preserves notified_at.
    res_2 = await process_single_outbox_event(event_id, db_engine=db_module.engine)
    assert res_2["status"] == "SKIPPED"

    async with db_module.engine.connect() as conn:
        wl_row_2 = (
            (
                await conn.execute(
                    text("SELECT notified_at FROM waitlist_entries WHERE id = :id"),
                    {"id": wl_entry_id},
                )
            )
            .mappings()
            .one()
        )
    assert wl_row_2["notified_at"] == first_notified_at


@pytest.mark.asyncio
async def test_atomic_claim_and_max_retries_transition_to_failed(client):
    """
    - Two concurrent workers claiming the same PENDING event: only one executes, other gets SKIPPED.
    - Five consecutive failures increment retry_count to 5 and permanently mark FAILED.
    """
    async with db_module.engine.begin() as conn:
        event_id = await insert_outbox_event(
            conn,
            event_type=EVENT_APPOINTMENT_SLOT_RELEASED,
            aggregate_id=88888,
            payload={"appointment_id": 88888},
        )

    execution_count = 0

    async def slow_success_handler(conn, event_row, now):
        nonlocal execution_count
        execution_count += 1
        await asyncio.sleep(0.1)

    # Only one concurrent worker claims and executes the event.
    r1, r2 = await asyncio.gather(
        process_single_outbox_event(
            event_id, db_engine=db_module.engine, handler_override=slow_success_handler
        ),
        process_single_outbox_event(
            event_id, db_engine=db_module.engine, handler_override=slow_success_handler
        ),
    )
    statuses = sorted([r1["status"], r2["status"]])
    assert statuses == ["PROCESSED", "SKIPPED"]
    assert execution_count == 1

    # Five consecutive failures transition the event to FAILED on the fifth attempt.
    async with db_module.engine.begin() as conn:
        fail_event_id = await insert_outbox_event(
            conn,
            event_type=EVENT_APPOINTMENT_SLOT_RELEASED,
            aggregate_id=99999,
            payload={"appointment_id": 99999},
        )

    async def always_fail_handler(conn, event_row, now):
        raise RuntimeError("Simulated transient external error")

    for attempt in range(1, 5):
        res = await process_single_outbox_event(
            fail_event_id,
            db_engine=db_module.engine,
            handler_override=always_fail_handler,
        )
        assert res["status"] == "RETRY_SCHEDULED"
        assert res["retry_count"] == attempt

        if attempt == 1:
            # Backdate created_at to 60s ago so the old created_at-based query WOULD have dispatched it,
            # proving that next_attempt_at (in the future) is what blocks premature dispatch.
            async with db_module.engine.begin() as conn:
                await conn.execute(
                    text(
                        "UPDATE outbox_events SET created_at = NOW() - INTERVAL 60 SECOND WHERE id = :id"
                    ),
                    {"id": fail_event_id},
                )
                ts_row = (
                    (
                        await conn.execute(
                            text(
                                "SELECT created_at, next_attempt_at FROM outbox_events WHERE id = :id"
                            ),
                            {"id": fail_event_id},
                        )
                    )
                    .mappings()
                    .one()
                )
            assert ts_row["next_attempt_at"] > ts_row["created_at"]

            premature_dispatches: list[int] = []
            with patch.object(
                process_outbox_event,
                "delay",
                side_effect=lambda eid: premature_dispatches.append(eid),
            ):
                await sweep_outbox_events(db_engine=db_module.engine)
            assert fail_event_id not in premature_dispatches

    final_res = await process_single_outbox_event(
        fail_event_id, db_engine=db_module.engine, handler_override=always_fail_handler
    )
    assert final_res["status"] == "FAILED"
    assert final_res["retry_count"] == 5

    async with db_module.engine.connect() as conn:
        db_row = (
            (
                await conn.execute(
                    text(
                        "SELECT status, retry_count FROM outbox_events WHERE id = :id"
                    ),
                    {"id": fail_event_id},
                )
            )
            .mappings()
            .one()
        )
    assert db_row["status"] == "FAILED"
    assert int(db_row["retry_count"]) == 5


@pytest.mark.asyncio
async def test_sweeper_recovers_crashed_processing_and_lost_pending_events(client):
    """
    - Stuck PROCESSING (>120s) is returned to PENDING WITHOUT incrementing retry_count.
    - Stale PENDING (>25s, e.g. lost .delay()) is dispatched by sweeper.
    """
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                "DELETE FROM outbox_events WHERE aggregate_id IN (70001, 70002, 70003)"
            )
        )
        await conn.execute(
            text(
                """
                INSERT INTO outbox_events (
                    event_type, aggregate_id, payload, status, retry_count,
                    created_at, next_attempt_at, updated_at
                )
                VALUES
                    (
                        'APPOINTMENT_SLOT_RELEASED', 70001, CAST('{}' AS JSON),
                        'PENDING', 0,
                        NOW() - INTERVAL 40 SECOND,
                        NOW() - INTERVAL 40 SECOND,
                        NOW() - INTERVAL 40 SECOND
                    ),
                    (
                        'APPOINTMENT_SLOT_RELEASED', 70002, CAST('{}' AS JSON),
                        'PROCESSING', 2,
                        NOW() - INTERVAL 200 SECOND,
                        NOW() - INTERVAL 200 SECOND,
                        NOW() - INTERVAL 150 SECOND
                    ),
                    (
                        'APPOINTMENT_SLOT_RELEASED', 70003, CAST('{}' AS JSON),
                        'PENDING', 1,
                        NOW() - INTERVAL 60 SECOND,
                        NOW() + INTERVAL 60 SECOND,
                        NOW() - INTERVAL 5 SECOND
                    )
                """
            )
        )
        rows = (
            (
                await conn.execute(
                    text(
                        """
                    SELECT id, aggregate_id FROM outbox_events
                    WHERE aggregate_id IN (70001, 70002, 70003)
                    ORDER BY aggregate_id ASC
                    """
                    )
                )
            )
            .mappings()
            .all()
        )
        pending_id = int(rows[0]["id"])
        crashed_id = int(rows[1]["id"])
        backoff_id = int(rows[2]["id"])

    dispatched: list[int] = []
    with patch.object(
        process_outbox_event, "delay", side_effect=lambda eid: dispatched.append(eid)
    ):
        summary = await sweep_outbox_events(db_engine=db_module.engine)

    assert summary["rescued_processing"] >= 1
    assert pending_id in dispatched
    assert crashed_id in dispatched
    assert backoff_id not in dispatched

    # Verify crashed_id was reset to PENDING with retry_count still == 2 (not incremented by sweeper)
    async with db_module.engine.connect() as conn:
        crashed_row = (
            (
                await conn.execute(
                    text(
                        "SELECT status, retry_count FROM outbox_events WHERE id = :id"
                    ),
                    {"id": crashed_id},
                )
            )
            .mappings()
            .one()
        )
    assert crashed_row["status"] == "PENDING"
    assert int(crashed_row["retry_count"]) == 2
