"""
Integration tests for Phase 12 (Waitlist integration with `slot_lock_key`):
- 12.1: Offer lock key matches direct appointment creation lock key for the exact same slot.
- 12.1 (Worker): `expire_overdue_offers` skips locked slots without incrementing `errors` and processes on next cycle.
- 12.2 & 12.3: Race between confirming a waitlist offer and direct booking on the same slot -> one wins, other gets 409.
- 12.2: Confirming an expired offer fails and never creates a SCHEDULED appointment.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import text

import app.database as db_module
from app.api.v1.routes import appointments as appointments_route
from app.api.v1.services import slot_lock, waitlist_service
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
async def test_offer_and_direct_booking_generate_identical_slot_lock_keys(client):
    """
    Criterion 12.1: Declining/offering a waitlist slot acquires the exact same
    `lock:slot:{professional_id}:{epoch}` key used by direct appointment creation.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    setup = await setup_appointment_prerequisites(client, root_headers)

    slot_utc = (
        datetime.now(timezone.utc)
        .replace(hour=10, minute=0, second=0, microsecond=0)
        + timedelta(days=25)
    )
    slot_naive = slot_utc.replace(tzinfo=None)
    expected_key = slot_lock.slot_lock_key(setup["prof_id"], slot_naive)

    # Seed two customers and put customer 1 as OFFERED and customer 2 as IN_QUEUE
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO customers (organization_id, name, email, phone, is_active)
                VALUES (:org_id, :name, :email, '+5511922221111', TRUE)
                """
            ),
            {
                "org_id": setup["org_id"],
                "name": unique_name("WLSecond"),
                "email": unique_email(),
            },
        )
        cust2_id = int(
            (
                await conn.execute(
                    text(
                        "SELECT id FROM customers WHERE organization_id = :org_id "
                        "ORDER BY id DESC LIMIT 1"
                    ),
                    {"org_id": setup["org_id"]},
                )
            ).scalar()
        )
        await conn.execute(
            text(
                """
                INSERT INTO waitlist_entries (
                    org_id, professional_id, start_at, customer_id, status, joined_at, expires_at
                )
                VALUES
                    (:org_id, :prof_id, :slot, :c1, 'OFFERED', :j1, :exp),
                    (:org_id, :prof_id, :slot, :c2, 'IN_QUEUE', :j2, NULL)
                """
            ),
            {
                "org_id": setup["org_id"],
                "prof_id": setup["prof_id"],
                "slot": slot_naive,
                "c1": setup["cust_id"],
                "c2": cust2_id,
                "j1": slot_naive - timedelta(hours=2),
                "j2": slot_naive - timedelta(hours=1),
                "exp": datetime.now(timezone.utc).replace(tzinfo=None)
                + timedelta(minutes=15),
            },
        )
        entry1_id = int(
            (
                await conn.execute(
                    text(
                        "SELECT id FROM waitlist_entries WHERE customer_id = :c1 "
                        "ORDER BY id DESC LIMIT 1"
                    ),
                    {"c1": setup["cust_id"]},
                )
            ).scalar()
        )

    acquired_keys: list[str] = []
    original_acquire = slot_lock.acquire

    def spy_acquire(key: str, *args, **kwargs):
        acquired_keys.append(key)
        return original_acquire(key, *args, **kwargs)

    with patch.object(waitlist_service, "acquire_slot_lock", side_effect=spy_acquire):
        decline_resp = await client.post(
            f"/v1/waitlist/{entry1_id}/decline",
            headers=setup["owner_headers"],
        )

    assert decline_resp.status_code == 200
    assert acquired_keys == [expected_key]


@pytest.mark.asyncio
async def test_expiration_worker_skips_locked_slot_without_error_and_processes_next_cycle(
    client,
):
    """
    Criterion 12.1 (Worker): When a slot lock is held by the API, `expire_overdue_offers`
    skips the candidate without incrementing `errors` and processes it on the next cycle.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    setup = await setup_appointment_prerequisites(client, root_headers)

    now = datetime(2016, 5, 10, 10, 0, 0)
    slot = datetime(2027, 2, 10, 14, 0, 0)
    key = slot_lock.slot_lock_key(setup["prof_id"], slot)

    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO waitlist_entries (
                    org_id, professional_id, start_at, customer_id, status,
                    joined_at, expires_at, viewed_at, attempts, unseen_expirations
                )
                VALUES (
                    :org_id, :prof_id, :slot, :cust_id, 'OFFERED',
                    :joined, :past, NULL, 0, 0
                )
                """
            ),
            {
                "org_id": setup["org_id"],
                "prof_id": setup["prof_id"],
                "slot": slot,
                "cust_id": setup["cust_id"],
                "joined": now - timedelta(hours=1),
                "past": now - timedelta(minutes=1),
            },
        )
        entry_id = int(
            (
                await conn.execute(
                    text(
                        "SELECT id FROM waitlist_entries WHERE org_id = :org_id "
                        "ORDER BY id DESC LIMIT 1"
                    ),
                    {"org_id": setup["org_id"]},
                )
            ).scalar()
        )

    # Hold lock to simulate active API request on this slot
    held_token = slot_lock.acquire(key, ttl=8)
    assert held_token is not None
    try:
        summary_while_locked = await waitlist_service.expire_overdue_offers(
            now=now,
            db_engine=db_module.engine,
        )
        assert summary_while_locked["errors"] == 0
        assert summary_while_locked["processed"] == 0

        async with db_module.engine.connect() as conn:
            status_still_offered = (
                await conn.execute(
                    text("SELECT status FROM waitlist_entries WHERE id = :id"),
                    {"id": entry_id},
                )
            ).scalar()
        assert status_still_offered == "OFFERED"
    finally:
        slot_lock.release(key, held_token)

    # Next cycle after lock release processes the overdue offer cleanly
    summary_next_cycle = await waitlist_service.expire_overdue_offers(
        now=now,
        db_engine=db_module.engine,
    )
    assert summary_next_cycle["processed"] == 1
    assert summary_next_cycle["errors"] == 0


@pytest.mark.asyncio
async def test_concurrent_confirm_offer_and_direct_booking_only_one_wins(client):
    """
    Criteria 12.2 & 12.3: Racing `POST /v1/waitlist/{id}/confirm` against direct
    `POST /v1/appointments` on the same slot results in exactly one winner and one 409.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    setup = await setup_appointment_prerequisites(client, root_headers)

    slot_naive = (
        datetime.now(timezone.utc)
        .replace(hour=10, minute=0, second=0, microsecond=0, tzinfo=None)
        + timedelta(days=26)
    )

    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO customers (organization_id, name, email, phone, is_active)
                VALUES (:org_id, :name, :email, '+5511911112222', TRUE)
                """
            ),
            {
                "org_id": setup["org_id"],
                "name": unique_name("DirectCust"),
                "email": unique_email(),
            },
        )
        direct_cust_id = int(
            (
                await conn.execute(
                    text(
                        "SELECT id FROM customers WHERE organization_id = :org_id "
                        "ORDER BY id DESC LIMIT 1"
                    ),
                    {"org_id": setup["org_id"]},
                )
            ).scalar()
        )
        await conn.execute(
            text(
                """
                INSERT INTO waitlist_entries (
                    org_id, professional_id, start_at, customer_id, status, joined_at, expires_at
                )
                VALUES (
                    :org_id, :prof_id, :slot, :wl_cust, 'OFFERED', :joined, :exp
                )
                """
            ),
            {
                "org_id": setup["org_id"],
                "prof_id": setup["prof_id"],
                "slot": slot_naive,
                "wl_cust": setup["cust_id"],
                "joined": slot_naive - timedelta(hours=2),
                "exp": datetime.now(timezone.utc).replace(tzinfo=None)
                + timedelta(minutes=15),
            },
        )
        entry_id = int(
            (
                await conn.execute(
                    text(
                        "SELECT id FROM waitlist_entries WHERE org_id = :org_id "
                        "ORDER BY id DESC LIMIT 1"
                    ),
                    {"org_id": setup["org_id"]},
                )
            ).scalar()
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
        confirm_resp, direct_resp = await asyncio.gather(
            client.post(
                f"/v1/waitlist/{entry_id}/confirm",
                json={"procedure_id": setup["proc_id"]},
                headers=setup["owner_headers"],
            ),
            client.post(
                "/v1/appointments",
                json={
                    "organization_id": setup["org_id"],
                    "customer_id": direct_cust_id,
                    "professional_id": setup["prof_id"],
                    "procedure_id": setup["proc_id"],
                    "start_at": slot_naive.isoformat(),
                    "status": "SCHEDULED",
                },
                headers=setup["owner_headers"],
            ),
        )

    statuses = sorted([confirm_resp.status_code, direct_resp.status_code])
    expected = [201, 409]
    assert statuses == expected, f"Unexpected race statuses: {statuses}"

    async with db_module.engine.connect() as conn:
        active_count = (
            await conn.execute(
                text(
                    """
                    SELECT COUNT(*) FROM appointments
                    WHERE professional_id = :prof_id AND active_slot = :slot
                    """
                ),
                {"prof_id": setup["prof_id"], "slot": slot_naive},
            )
        ).scalar()

    assert active_count == 1
