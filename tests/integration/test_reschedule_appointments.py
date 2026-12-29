"""
Integration tests for Phase 9 (Rescheduling):
- Criterion 9.1: Reschedule cancels old appointment (active_slot NULL), creates new appointment
  with rescheduled_from_id, and offers freed origin slot to waitlist.
- Criterion 9.2: Cross-professional reschedule locks both professionals deterministically
  and moves active_slot to the destination professional.
- Criterion 9.3: Mandatory rollback test — forcing destination INSERT failure (1062) after
  cancelling old appointment rolls back both changes, keeping old appointment SCHEDULED.
- Criterion 9.4: Concurrent reschedules to the same destination slot yield one 200 and one 409,
  leaving exactly one SCHEDULED row at the destination.
- Criterion 9.5: Rescheduling to the exact same slot (origin == destination) succeeds via
  UPDATE-before-INSERT without violating uq_prof_active_slot.
- Criterion 9.6: Route fixes — ignores client end_at, returns 422 when no fields change,
  and records rescheduled_from_id / previous_appointment_id in audit_logs.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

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


async def _book_slot(
    client, setup: dict, start_at_naive: datetime, prof_id: int | None = None
) -> int:
    target_prof = prof_id or setup["prof_id"]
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
                "professional_id": target_prof,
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
                    "prof_id": target_prof,
                    "start_at": start_at_naive,
                },
            )
        ).scalar()
    return int(appt_id)


@pytest.mark.asyncio
async def test_reschedule_cancels_old_creates_new_and_offers_origin_to_waitlist(client):
    """
    Criterion 9.1 & 9.6:
- Old appointment transitions to CANCELLED with active_slot IS NULL.
- New appointment is created with SCHEDULED, rescheduled_from_id == old_id, and
      end_at derived from procedure duration (ignoring client end_at).
- Freed origin slot is immediately offered to next eligible waitlist entry.
- Audit log records new entity_id and rescheduled_from_id.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    setup = await setup_appointment_prerequisites(client, root_headers)

    origin_slot = (
        datetime.now(timezone.utc).replace(
            hour=14, minute=0, second=0, microsecond=0, tzinfo=None
        )
        + timedelta(days=16)
    )
    dest_slot = origin_slot.replace(hour=9, minute=0)

    old_appt_id = await _book_slot(client, setup, origin_slot)

    # Add a waiting customer on origin_slot
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO customers (organization_id, name, email, phone, is_active)
                VALUES (:org_id, :name, :email, '+5511944443333', TRUE)
                """
            ),
            {
                "org_id": setup["org_id"],
                "name": unique_name("WaitlistOrigin"),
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
            "start_at": origin_slot.replace(tzinfo=timezone.utc).isoformat(),
        },
        headers=setup["owner_headers"],
    )
    assert wl_resp.status_code == 201
    wl_entry_id = wl_resp.json()["id"]

    # Send bogus client end_at (+99 minutes) to confirm server ignores it and derives +30m
    bogus_client_end = dest_slot + timedelta(minutes=99)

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
        patch_resp = await client.patch(
            f"/v1/appointments/{old_appt_id}",
            json={
                "customer_id": setup["cust_id"],
                "professional_id": setup["prof_id"],
                "procedure_id": setup["proc_id"],
                "start_at": dest_slot.isoformat(),
                "end_at": bogus_client_end.isoformat(),
            },
            headers=setup["owner_headers"],
        )

    assert patch_resp.status_code == 200, patch_resp.text
    body = patch_resp.json()
    new_appt_id = int(body["id"])
    assert new_appt_id != old_appt_id
    assert int(body["rescheduled_from_id"]) == old_appt_id
    assert datetime.fromisoformat(body["start_at"]) == dest_slot
    assert datetime.fromisoformat(body["end_at"]) == dest_slot + timedelta(minutes=30)

    # Verify DB state for old row, new row, waitlist entry, and audit log
    async with db_module.engine.connect() as conn:
        old_row = (
            (
                await conn.execute(
                    text("SELECT status, active_slot FROM appointments WHERE id = :id"),
                    {"id": old_appt_id},
                )
            )
            .mappings()
            .one()
        )
        new_row = (
            (
                await conn.execute(
                    text(
                        "SELECT status, active_slot, rescheduled_from_id FROM appointments WHERE id = :id"
                    ),
                    {"id": new_appt_id},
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
        audit_row = (
            (
                await conn.execute(
                    text(
                        """
                        SELECT entity_id, new_values FROM audit_logs
                        WHERE entity_type = 'APPOINTMENT' AND entity_id = :new_id AND action = 'UPDATE'
                        ORDER BY id DESC LIMIT 1
                        """
                    ),
                    {"new_id": new_appt_id},
                )
            )
            .mappings()
            .one_or_none()
        )

    assert old_row["status"] == "CANCELLED"
    assert old_row["active_slot"] is None
    assert new_row["status"] == "SCHEDULED"
    assert new_row["active_slot"] == dest_slot
    assert int(new_row["rescheduled_from_id"]) == old_appt_id
    assert wl_status == "OFFERED"
    assert audit_row is not None


@pytest.mark.asyncio
async def test_reschedule_across_different_professionals(client):
    """
    Criterion 9.2: Rescheduling to another professional locks both professionals
    and moves active_slot to the destination professional.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    setup = await setup_appointment_prerequisites(client, root_headers)

    # Create second professional in same org with same procedure and working hours
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO professionals (organization_id, name, buffer_time_minutes, is_active)
                VALUES (:org_id, :name, 0, TRUE)
                """
            ),
            {"org_id": setup["org_id"], "name": unique_name("Dr. Dest")},
        )
        prof_b_id = int(
            (
                await conn.execute(
                    text(
                        "SELECT id FROM professionals WHERE organization_id = :org_id ORDER BY id DESC LIMIT 1"
                    ),
                    {"org_id": setup["org_id"]},
                )
            ).scalar()
        )
        await conn.execute(
            text(
                """
                INSERT INTO professional_procedures (organization_id, professional_id, procedure_id, is_active)
                VALUES (:org_id, :prof_id, :proc_id, TRUE)
                """
            ),
            {
                "org_id": setup["org_id"],
                "prof_id": prof_b_id,
                "proc_id": setup["proc_id"],
            },
        )
        for day in range(1, 8):
            await conn.execute(
                text(
                    """
                    INSERT INTO working_hours (professional_id, weekday, start_time, end_time, is_active)
                    VALUES (:prof_id, :day, '08:00:00', '18:00:00', TRUE)
                    """
                ),
                {"prof_id": prof_b_id, "day": day},
            )

    slot_a = (
        datetime.now(timezone.utc).replace(
            hour=10, minute=0, second=0, microsecond=0, tzinfo=None
        )
        + timedelta(days=17)
    )
    slot_b = slot_a.replace(hour=11, minute=0)
    old_appt_id = await _book_slot(client, setup, slot_a, prof_id=setup["prof_id"])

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
        resp = await client.patch(
            f"/v1/appointments/{old_appt_id}",
            json={
                "customer_id": setup["cust_id"],
                "professional_id": prof_b_id,
                "procedure_id": setup["proc_id"],
                "start_at": slot_b.isoformat(),
            },
            headers=setup["owner_headers"],
        )

    assert resp.status_code == 200, resp.text
    new_appt_id = int(resp.json()["id"])

    async with db_module.engine.connect() as conn:
        old_row = (
            (
                await conn.execute(
                    text("SELECT status, active_slot FROM appointments WHERE id = :id"),
                    {"id": old_appt_id},
                )
            )
            .mappings()
            .one()
        )
        new_row = (
            (
                await conn.execute(
                    text(
                        "SELECT professional_id, status, active_slot FROM appointments WHERE id = :id"
                    ),
                    {"id": new_appt_id},
                )
            )
            .mappings()
            .one()
        )

    assert old_row["status"] == "CANCELLED"
    assert old_row["active_slot"] is None
    assert int(new_row["professional_id"]) == prof_b_id
    assert new_row["status"] == "SCHEDULED"
    assert new_row["active_slot"] == slot_b


@pytest.mark.asyncio
async def test_reschedule_rollback_restores_old_appointment_when_insert_fails(client):
    """
    Criterion 9.3 (Mandatory Rollback Test):
    Simulate availability returning destination slot as free while another active row
    already occupies destination in DB. The destination INSERT hits MySQL 1062, and the
    transaction ROLLBACK must restore the original appointment to SCHEDULED with active_slot intact.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    setup = await setup_appointment_prerequisites(client, root_headers)

    origin_slot = (
        datetime.now(timezone.utc).replace(
            hour=14, minute=0, second=0, microsecond=0, tzinfo=None
        )
        + timedelta(days=18)
    )
    dest_slot = origin_slot.replace(hour=9, minute=0)

    old_appt_id = await _book_slot(client, setup, origin_slot)
    # Occupy destination slot with another active appointment
    _ = await _book_slot(client, setup, dest_slot)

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
        # Bypass availability check so execution cancels old row and then hits 1062 on INSERT
        patch(
            "app.api.v1.services.availability_service.availability_service",
            new=AsyncMock(return_value=[dest_slot]),
        ),
    ):
        resp = await client.patch(
            f"/v1/appointments/{old_appt_id}",
            json={
                "customer_id": setup["cust_id"],
                "professional_id": setup["prof_id"],
                "procedure_id": setup["proc_id"],
                "start_at": dest_slot.isoformat(),
            },
            headers=setup["owner_headers"],
        )

    assert resp.status_code == 409

    # Confirm ROLLBACK kept original appointment untouched as SCHEDULED with active_slot
    async with db_module.engine.connect() as conn:
        old_row = (
            (
                await conn.execute(
                    text("SELECT status, active_slot FROM appointments WHERE id = :id"),
                    {"id": old_appt_id},
                )
            )
            .mappings()
            .one()
        )

    assert old_row["status"] == "SCHEDULED"
    assert old_row["active_slot"] == origin_slot


@pytest.mark.asyncio
async def test_concurrent_reschedules_to_same_destination_one_200_one_409(client):
    """
    Criterion 9.4: Two appointments rescheduled simultaneously to the same destination slot
    result in one 200 OK and one 409 Conflict, with exactly one SCHEDULED row at destination.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    setup = await setup_appointment_prerequisites(client, root_headers)

    day_base = (
        datetime.now(timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0, tzinfo=None
        )
        + timedelta(days=19)
    )
    origin_1 = day_base.replace(hour=16, minute=0)
    origin_2 = day_base.replace(hour=14, minute=0)
    dest_slot = day_base.replace(hour=9, minute=0)

    appt_1 = await _book_slot(client, setup, origin_1)
    appt_2 = await _book_slot(client, setup, origin_2)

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
        resp_1, resp_2 = await asyncio.gather(
            client.patch(
                f"/v1/appointments/{appt_1}",
                json={
                    "customer_id": setup["cust_id"],
                    "professional_id": setup["prof_id"],
                    "procedure_id": setup["proc_id"],
                    "start_at": dest_slot.isoformat(),
                },
                headers=setup["owner_headers"],
            ),
            client.patch(
                f"/v1/appointments/{appt_2}",
                json={
                    "customer_id": setup["cust_id"],
                    "professional_id": setup["prof_id"],
                    "procedure_id": setup["proc_id"],
                    "start_at": dest_slot.isoformat(),
                },
                headers=setup["owner_headers"],
            ),
        )

    statuses = sorted([resp_1.status_code, resp_2.status_code])
    expected = [200, 409]
    assert statuses == expected, f"Unexpected race statuses: {statuses}"

    async with db_module.engine.connect() as conn:
        dest_count = (
            await conn.execute(
                text(
                    """
                    SELECT COUNT(*) FROM appointments
                    WHERE professional_id = :prof_id
                    AND active_slot = :dest_slot
                    """
                ),
                {"prof_id": setup["prof_id"], "dest_slot": dest_slot},
            )
        ).scalar()

    assert dest_count == 1


@pytest.mark.asyncio
async def test_reschedule_to_exact_same_slot_succeeds_and_noop_patch_returns_422(client):
    """
    Criterion 9.5 & 9.6:
    - Rescheduling to the exact same slot (origin == destination) succeeds because
      UPDATE-before-INSERT frees active_slot before inserting the replacement row.
    - Calling PATCH with no changed fields returns 422 Unprocessable Entity.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    setup = await setup_appointment_prerequisites(client, root_headers)

    slot = (
        datetime.now(timezone.utc).replace(
            hour=10, minute=0, second=0, microsecond=0, tzinfo=None
        )
        + timedelta(days=20)
    )
    appt_id = await _book_slot(client, setup, slot)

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
        # 1. No-op PATCH (no fields changed) -> 422
        noop_resp = await client.patch(
            f"/v1/appointments/{appt_id}",
            json={
                "customer_id": setup["cust_id"],
                "professional_id": setup["prof_id"],
                "procedure_id": setup["proc_id"],
            },
            headers=setup["owner_headers"],
        )
        assert noop_resp.status_code == 422

        # 2. Reschedule to exact same slot -> 200, old CANCELLED, new SCHEDULED
        same_slot_resp = await client.patch(
            f"/v1/appointments/{appt_id}",
            json={
                "customer_id": setup["cust_id"],
                "professional_id": setup["prof_id"],
                "procedure_id": setup["proc_id"],
                "start_at": slot.isoformat(),
                "notes": "Confirmed same slot",
            },
            headers=setup["owner_headers"],
        )

    assert same_slot_resp.status_code == 200, same_slot_resp.text
    new_id = int(same_slot_resp.json()["id"])
    assert new_id != appt_id
    assert int(same_slot_resp.json()["rescheduled_from_id"]) == appt_id

    async with db_module.engine.connect() as conn:
        old_status = (
            await conn.execute(
                text("SELECT status FROM appointments WHERE id = :id"),
                {"id": appt_id},
            )
        ).scalar()
        new_row = (
            (
                await conn.execute(
                    text("SELECT status, active_slot FROM appointments WHERE id = :id"),
                    {"id": new_id},
                )
            )
            .mappings()
            .one()
        )

    assert old_status == "CANCELLED"
    assert new_row["status"] == "SCHEDULED"
    assert new_row["active_slot"] == slot

@pytest.mark.asyncio
async def test_patch_edge_cases_prof_change_procedure_recalc_and_invalid_reschedule_status(client):
    """
    Covers reviewer edge cases on PATCH:
    1. Changing `professional_id` without `start_at` is treated as a full reschedule
       (cancels old row, creates new row on destination professional with rescheduled_from_id).
    2. Changing `procedure_id` without `start_at` recalculates `end_at` using new duration.
    3. Rescheduling with `status != 'SCHEDULED'` (e.g., COMPLETED) is rejected with 422.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    setup = await setup_appointment_prerequisites(client, root_headers)

    # Create a second procedure with 60 minutes duration
    proc60_resp = await client.post(
        "/v1/procedures",
        json={
            "organization_id": setup["org_id"],
            "name": unique_name("Proc 60m"),
            "duration_minutes": 60,
            "price": "180.00",
            "is_active": True,
        },
        headers=setup["owner_headers"],
    )
    assert proc60_resp.status_code == 201
    proc60_id = int(proc60_resp.json()["message"].split("ProcedureID = ")[1].split(",")[0].rstrip("."))

    # Create a second professional offering both procedures
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO professionals (organization_id, name, buffer_time_minutes, is_active)
                VALUES (:org_id, :name, 0, TRUE)
                """
            ),
            {"org_id": setup["org_id"], "name": unique_name("Dr. Second")},
        )
        prof2_id = int(
            (
                await conn.execute(
                    text("SELECT id FROM professionals WHERE organization_id = :org_id ORDER BY id DESC LIMIT 1"),
                    {"org_id": setup["org_id"]},
                )
            ).scalar()
        )
        for pid in (setup["proc_id"], proc60_id):
            await conn.execute(
                text(
                    """
                    INSERT INTO professional_procedures (organization_id, professional_id, procedure_id, is_active)
                    VALUES (:org_id, :prof_id, :proc_id, TRUE)
                    """
                ),
                {"org_id": setup["org_id"], "prof_id": prof2_id, "proc_id": pid},
            )
        for day in range(1, 8):
            await conn.execute(
                text(
                    """
                    INSERT INTO working_hours (professional_id, weekday, start_time, end_time, is_active)
                    VALUES (:prof_id, :day, '08:00:00', '18:00:00', TRUE)
                    """
                ),
                {"prof_id": prof2_id, "day": day},
            )

    slot = (
        datetime.now(timezone.utc)
        .replace(hour=10, minute=0, second=0, microsecond=0, tzinfo=None)
        + timedelta(days=21)
    )
    appt_id = await _book_slot(client, setup, slot)

    with (
        patch.object(appointments_route, "search_appointment_by_id", new=search_appointment_as_dict),
        patch.object(appointments_route, "search_procedure_by_id", new=search_procedure_as_dict),
        patch.object(appointments_route, "search_professional_by_id", new=search_professional_as_dict),
    ):
        # Case 3: Reschedule with status=COMPLETED -> 422
        bad_status_resp = await client.patch(
            f"/v1/appointments/{appt_id}",
            json={
                "customer_id": setup["cust_id"],
                "professional_id": setup["prof_id"],
                "procedure_id": setup["proc_id"],
                "start_at": (slot + timedelta(hours=2)).isoformat(),
                "status": "COMPLETED",
            },
            headers=setup["owner_headers"],
        )
        assert bad_status_resp.status_code == 422

        # Case 2: Change procedure_id (30m -> 60m) without start_at -> recalculates end_at (+60m)
        proc_resp = await client.patch(
            f"/v1/appointments/{appt_id}",
            json={
                "customer_id": setup["cust_id"],
                "professional_id": setup["prof_id"],
                "procedure_id": proc60_id,
            },
            headers=setup["owner_headers"],
        )
        assert proc_resp.status_code == 200, proc_resp.text
        assert int(proc_resp.json()["id"]) == appt_id
        assert datetime.fromisoformat(proc_resp.json()["end_at"]) == slot + timedelta(minutes=60)

        # Case 1: Change professional_id without start_at -> cancel + insert on prof2_id
        prof_resp = await client.patch(
            f"/v1/appointments/{appt_id}",
            json={
                "customer_id": setup["cust_id"],
                "professional_id": prof2_id,
                "procedure_id": proc60_id,
            },
            headers=setup["owner_headers"],
        )
        assert prof_resp.status_code == 200, prof_resp.text
        new_id = int(prof_resp.json()["id"])
        assert new_id != appt_id
        assert int(prof_resp.json()["rescheduled_from_id"]) == appt_id
        assert int(prof_resp.json()["professional_id"]) == prof2_id