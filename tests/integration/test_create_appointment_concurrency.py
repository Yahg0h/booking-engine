"""
Integration tests for appointment creation concurrency:
- An active waitlist offer or queue on a slot blocks direct booking with 409.
- Concurrent creation via `asyncio.gather` yields one 201 and one 409,
  leaving exactly one SCHEDULED row in the database.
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
    search_procedure_as_dict,
    search_professional_as_dict,
    setup_appointment_prerequisites,
)


@pytest.mark.asyncio
async def test_create_appointment_blocked_when_slot_has_active_waitlist_offer(client):
    """
    If the slot has an OFFERED (or IN_QUEUE) waitlist entry,
    POST /v1/appointments returns 409 Conflict and inserts nothing.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    setup = await setup_appointment_prerequisites(client, root_headers)

    target_start = datetime.now(UTC).replace(
        hour=10, minute=0, second=0, microsecond=0, tzinfo=None
    ) + timedelta(days=9)

    # Seed another customer with an active OFFERED waitlist entry for this slot
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO customers (organization_id, name, email, phone, is_active)
                VALUES (:org_id, :name, :email, '+5511977776666', TRUE)
                """
            ),
            {
                "org_id": setup["org_id"],
                "name": unique_name("WaitlistHolder"),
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

        await conn.execute(
            text(
                """
                INSERT INTO waitlist_entries (
                    org_id, professional_id, start_at, customer_id, status, joined_at, expires_at
                )
                VALUES (
                    :org_id, :prof_id, :start_at, :cust_id, 'OFFERED', :joined, :expires
                )
                """
            ),
            {
                "org_id": setup["org_id"],
                "prof_id": setup["prof_id"],
                "start_at": target_start,
                "cust_id": wl_cust_id,
                "joined": target_start - timedelta(days=1),
                "expires": datetime.now(UTC).replace(tzinfo=None)
                + timedelta(minutes=15),
            },
        )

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
                "start_at": target_start.isoformat(),
                "status": "SCHEDULED",
            },
            headers=setup["owner_headers"],
        )

    assert resp.status_code == 409

    # Verify zero appointments were inserted for this slot
    async with db_module.engine.connect() as conn:
        count = (
            await conn.execute(
                text(
                    """
                    SELECT COUNT(*) FROM appointments
                    WHERE professional_id = :prof_id AND start_at = :start_at
                    """
                ),
                {"prof_id": setup["prof_id"], "start_at": target_start},
            )
        ).scalar()
    assert count == 0


@pytest.mark.asyncio
async def test_concurrent_create_appointment_race_one_201_one_409(client):
    """
    Two simultaneous POST /v1/appointments requests for the same
    professional and time slot result in exactly one 201 Created and one 409 Conflict,
    with exactly one SCHEDULED row persisted in MySQL.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    setup = await setup_appointment_prerequisites(client, root_headers)

    target_start = datetime.now(UTC).replace(
        hour=15, minute=0, second=0, microsecond=0, tzinfo=None
    ) + timedelta(days=10)

    payload = {
        "organization_id": setup["org_id"],
        "customer_id": setup["cust_id"],
        "professional_id": setup["prof_id"],
        "procedure_id": setup["proc_id"],
        "start_at": target_start.isoformat(),
        "status": "SCHEDULED",
    }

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
        resp_1, resp_2 = await asyncio.gather(
            client.post(
                "/v1/appointments", json=payload, headers=setup["owner_headers"]
            ),
            client.post(
                "/v1/appointments", json=payload, headers=setup["owner_headers"]
            ),
        )

    statuses = sorted([resp_1.status_code, resp_2.status_code])
    expected_statuses = [201, 409]
    assert statuses == expected_statuses, (
        f"Unexpected statuses: {statuses} ({resp_1.text} | {resp_2.text})"
    )

    async with db_module.engine.connect() as conn:
        scheduled_count = (
            await conn.execute(
                text(
                    """
                    SELECT COUNT(*) FROM appointments
                    WHERE organization_id = :org_id
                      AND professional_id = :prof_id
                      AND start_at = :start_at
                      AND status = 'SCHEDULED'
                    """
                ),
                {
                    "org_id": setup["org_id"],
                    "prof_id": setup["prof_id"],
                    "start_at": target_start,
                },
            )
        ).scalar()

    assert scheduled_count == 1
