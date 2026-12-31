"""
Integration tests for cancellation and appointment status transitions:
- DELETE, PATCH CANCELLED, and PATCH NO_SHOW share the same cancellation flow
  (Redis lock -> professional FOR UPDATE -> appointment FOR UPDATE -> active_slot NULL -> waitlist offer).
- Cancelling an already CANCELLED appointment fails with business conflict (409) without modifying DB.
- PATCH status transitions:
  - SCHEDULED -> COMPLETED uses lock/re-read and keeps active_slot occupied.
  - SCHEDULED -> CANCELLED / NO_SHOW frees active_slot (NULL) and triggers waitlist offer.
  - Reopening CANCELLED -> SCHEDULED acquires lock, enforces uq_prof_active_slot (409 if taken), or succeeds if free.
- Concurrent DELETE (cancel) vs PATCH (COMPLETED) leaves the database consistent (one succeeds, one fails with 409, zero 500s).
"""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import text

import app.database as db_module
from app.api.v1.routes import appointments as appointments_route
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


async def _create_scheduled_appointment(
    client, setup: dict, start_at_naive: datetime
) -> int:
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
        resp = await client.post(
            "/v1/appointments",
            json={
                "organization_id": setup["org_id"],
                "customer_id": setup["cust_id"],
                "professional_id": setup["prof_id"],
                "procedure_id": setup["proc_id"],
                "start_at": start_at_naive.isoformat(),
                "status": "SCHEDULED",
            },
            headers=setup["owner_headers"],
        )
    assert resp.status_code == 201, resp.text

    async with db_module.engine.connect() as conn:
        appt_id = (
            await conn.execute(
                text(
                    """
                    SELECT id FROM appointments
                    WHERE organization_id = :org_id AND professional_id = :prof_id AND start_at = :start_at
                    ORDER BY id DESC LIMIT 1
                    """
                ),
                {
                    "org_id": setup["org_id"],
                    "prof_id": setup["prof_id"],
                    "start_at": start_at_naive,
                },
            )
        ).scalar()
    return int(appt_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_mode", ["DELETE", "PATCH_CANCELLED", "PATCH_NO_SHOW"])
async def test_unified_cancellation_paths_free_slot_and_offer_waitlist(
    client, cancel_mode
):
    """
    DELETE, PATCH(status=CANCELLED), and PATCH(status=NO_SHOW) all go through the unified
    cancellation flow: set active_slot to NULL and offer the freed slot to the waitlist.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    setup = await setup_appointment_prerequisites(client, root_headers)

    slot_start = datetime.now(UTC).replace(
        hour=10, minute=0, second=0, microsecond=0, tzinfo=None
    ) + timedelta(days=11)
    appt_id = await _create_scheduled_appointment(client, setup, slot_start)

    # Seed a second customer on the waitlist for this exact slot
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO customers (organization_id, name, email, phone, is_active)
                VALUES (:org_id, :name, :email, '+5511966665555', TRUE)
                """
            ),
            {
                "org_id": setup["org_id"],
                "name": unique_name("WaitlistNext"),
                "email": unique_email(),
            },
        )
        wl_cust_id = (
            await conn.execute(
                text(
                    "SELECT id FROM customers WHERE organization_id = :org_id ORDER BY id DESC LIMIT 1"
                ),
                {"org_id": setup["org_id"]},
            )
        ).scalar()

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
    wl_entry_id = wl_resp.json()["id"]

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
    ):
        if cancel_mode == "DELETE":
            resp = await client.delete(
                f"/v1/appointments/{appt_id}", headers=setup["owner_headers"]
            )
            expected_status = "CANCELLED"
        elif cancel_mode == "PATCH_CANCELLED":
            resp = await client.patch(
                f"/v1/appointments/{appt_id}",
                json={
                    "customer_id": setup["cust_id"],
                    "professional_id": setup["prof_id"],
                    "procedure_id": setup["proc_id"],
                    "status": "CANCELLED",
                },
                headers=setup["owner_headers"],
            )
            expected_status = "CANCELLED"
        else:
            resp = await client.patch(
                f"/v1/appointments/{appt_id}",
                json={
                    "customer_id": setup["cust_id"],
                    "professional_id": setup["prof_id"],
                    "procedure_id": setup["proc_id"],
                    "status": "NO_SHOW",
                },
                headers=setup["owner_headers"],
            )
            expected_status = "NO_SHOW"

    assert resp.status_code == 200, resp.text

    # Verify appointment status, active_slot IS NULL, and waitlist entry became OFFERED
    async with db_module.engine.connect() as conn:
        appt_row = (
            (
                await conn.execute(
                    text("SELECT status, active_slot FROM appointments WHERE id = :id"),
                    {"id": appt_id},
                )
            )
            .mappings()
            .one()
        )
        wl_status = (
            await conn.execute(
                text("SELECT status FROM waitlist_entries WHERE id = :id"),
                {"id": wl_entry_id},
            )
        ).scalar()

    assert appt_row["status"] == expected_status
    assert appt_row["active_slot"] is None
    assert wl_status == "OFFERED"


@pytest.mark.asyncio
async def test_cancel_already_cancelled_appointment_returns_409_and_does_not_alter_db(
    client,
):
    """
    Attempting to cancel an appointment that is already CANCELLED
    must fail with 409 Conflict and leave updated_at / rows untouched.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    setup = await setup_appointment_prerequisites(client, root_headers)

    slot_start = datetime.now(UTC).replace(
        hour=11, minute=0, second=0, microsecond=0, tzinfo=None
    ) + timedelta(days=12)
    appt_id = await _create_scheduled_appointment(client, setup, slot_start)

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
    ):
        first_cancel = await client.delete(
            f"/v1/appointments/{appt_id}", headers=setup["owner_headers"]
        )
        assert first_cancel.status_code == 200

        async with db_module.engine.connect() as conn:
            before_row = (
                (
                    await conn.execute(
                        text(
                            "SELECT status, updated_at FROM appointments WHERE id = :id"
                        ),
                        {"id": appt_id},
                    )
                )
                .mappings()
                .one()
            )

        second_cancel = await client.delete(
            f"/v1/appointments/{appt_id}", headers=setup["owner_headers"]
        )
        assert second_cancel.status_code == 409

        async with db_module.engine.connect() as conn:
            after_row = (
                (
                    await conn.execute(
                        text(
                            "SELECT status, updated_at FROM appointments WHERE id = :id"
                        ),
                        {"id": appt_id},
                    )
                )
                .mappings()
                .one()
            )

    assert after_row["status"] == before_row["status"] == "CANCELLED"
    assert after_row["updated_at"] == before_row["updated_at"]


@pytest.mark.asyncio
async def test_patch_completed_and_reopen_cancelled_transitions(client):
    """
    - SCHEDULED -> COMPLETED preserves active_slot (still occupied).
    - Reopening CANCELLED -> SCHEDULED succeeds when slot is free, and fails with 409
      when another appointment already occupies the slot.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    setup = await setup_appointment_prerequisites(client, root_headers)

    slot_a = datetime.now(UTC).replace(
        hour=15, minute=0, second=0, microsecond=0, tzinfo=None
    ) + timedelta(days=13)
    slot_b = slot_a.replace(hour=9, minute=0)

    appt_a = await _create_scheduled_appointment(client, setup, slot_a)
    appt_b = await _create_scheduled_appointment(client, setup, slot_b)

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
    ):
        # 1. Mark appt_a as COMPLETED -> active_slot stays populated
        comp_resp = await client.patch(
            f"/v1/appointments/{appt_a}",
            json={
                "customer_id": setup["cust_id"],
                "professional_id": setup["prof_id"],
                "procedure_id": setup["proc_id"],
                "status": "COMPLETED",
            },
            headers=setup["owner_headers"],
        )
        assert comp_resp.status_code == 200
        async with db_module.engine.connect() as conn:
            row_a = (
                (
                    await conn.execute(
                        text(
                            "SELECT status, active_slot FROM appointments WHERE id = :id"
                        ),
                        {"id": appt_a},
                    )
                )
                .mappings()
                .one()
            )
        assert row_a["status"] == "COMPLETED"
        assert row_a["active_slot"] == slot_a

        # 2. Cancel appt_b, then reopen to SCHEDULED while slot_b is free -> succeeds (200)
        del_b = await client.delete(
            f"/v1/appointments/{appt_b}", headers=setup["owner_headers"]
        )
        assert del_b.status_code == 200
        reopen_free = await client.patch(
            f"/v1/appointments/{appt_b}",
            json={
                "customer_id": setup["cust_id"],
                "professional_id": setup["prof_id"],
                "procedure_id": setup["proc_id"],
                "status": "SCHEDULED",
            },
            headers=setup["owner_headers"],
        )
        assert reopen_free.status_code == 200

        # 3. Cancel appt_b again, book appt_c in slot_b, then try to reopen appt_b -> fails with 409
        del_b_again = await client.delete(
            f"/v1/appointments/{appt_b}", headers=setup["owner_headers"]
        )
        assert del_b_again.status_code == 200
        _ = await _create_scheduled_appointment(client, setup, slot_b)
        reopen_conflict = await client.patch(
            f"/v1/appointments/{appt_b}",
            json={
                "customer_id": setup["cust_id"],
                "professional_id": setup["prof_id"],
                "procedure_id": setup["proc_id"],
                "status": "SCHEDULED",
            },
            headers=setup["owner_headers"],
        )
        assert reopen_conflict.status_code == 409


@pytest.mark.asyncio
async def test_concurrent_cancel_and_complete_race_leaves_consistent_state(client):
    """
    Simultaneous DELETE (cancel) and PATCH (status=COMPLETED) on the
    same appointment must serialize cleanly: one returns 200, the other returns 409,
    zero 500 errors, and DB active_slot matches final status.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    setup = await setup_appointment_prerequisites(client, root_headers)

    slot_start = datetime.now(UTC).replace(
        hour=16, minute=0, second=0, microsecond=0, tzinfo=None
    ) + timedelta(days=14)
    appt_id = await _create_scheduled_appointment(client, setup, slot_start)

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
    ):
        cancel_resp, complete_resp = await asyncio.gather(
            client.delete(
                f"/v1/appointments/{appt_id}", headers=setup["owner_headers"]
            ),
            client.patch(
                f"/v1/appointments/{appt_id}",
                json={
                    "customer_id": setup["cust_id"],
                    "professional_id": setup["prof_id"],
                    "procedure_id": setup["proc_id"],
                    "status": "COMPLETED",
                },
                headers=setup["owner_headers"],
            ),
        )

    statuses = sorted([cancel_resp.status_code, complete_resp.status_code])
    expected = [200, 409]
    assert statuses == expected, f"Unexpected race statuses: {statuses}"

    async with db_module.engine.connect() as conn:
        final_row = (
            (
                await conn.execute(
                    text("SELECT status, active_slot FROM appointments WHERE id = :id"),
                    {"id": appt_id},
                )
            )
            .mappings()
            .one()
        )

    if final_row["status"] == "CANCELLED":
        assert final_row["active_slot"] is None
    else:
        assert final_row["status"] == "COMPLETED"
        assert final_row["active_slot"] == slot_start


@pytest.mark.asyncio
async def test_patch_with_start_at_only_derives_end_at_and_end_at_without_start_at_returns_422(
    client,
):
    """
    Regression test:
    - Sending `start_at` without `end_at` derives `end_at` from procedure duration and updates the slot.
    - Sending `end_at` without `start_at` is rejected with 422 Unprocessable Entity.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    setup = await setup_appointment_prerequisites(client, root_headers)

    slot_initial = datetime.now(UTC).replace(
        hour=14, minute=0, second=0, microsecond=0, tzinfo=None
    ) + timedelta(days=15)
    slot_new = slot_initial.replace(hour=9, minute=0)
    appt_id = await _create_scheduled_appointment(client, setup, slot_initial)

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
    ):
        # 1. end_at without start_at -> 422
        bad_resp = await client.patch(
            f"/v1/appointments/{appt_id}",
            json={
                "customer_id": setup["cust_id"],
                "professional_id": setup["prof_id"],
                "procedure_id": setup["proc_id"],
                "end_at": (slot_initial + timedelta(minutes=45)).isoformat(),
            },
            headers=setup["owner_headers"],
        )
        assert bad_resp.status_code == 422

        # 2. start_at without end_at -> derives end_at (+30m) and returns 200
        ok_resp = await client.patch(
            f"/v1/appointments/{appt_id}",
            json={
                "customer_id": setup["cust_id"],
                "professional_id": setup["prof_id"],
                "procedure_id": setup["proc_id"],
                "start_at": slot_new.isoformat(),
            },
            headers=setup["owner_headers"],
        )
        assert ok_resp.status_code == 200
        new_id = int(ok_resp.json()["id"])

    async with db_module.engine.connect() as conn:
        row = (
            (
                await conn.execute(
                    text("SELECT start_at, end_at FROM appointments WHERE id = :id"),
                    {"id": new_id},
                )
            )
            .mappings()
            .one()
        )

    assert row["start_at"] == slot_new
    assert row["end_at"] == slot_new + timedelta(minutes=30)
