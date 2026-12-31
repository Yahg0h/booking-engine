"""
Integration tests for database constraints on waitlist_entries.
"""

from datetime import datetime

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

import app.database as db_module
from tests.conftest import (
    api_login_headers,
    api_register_root,
    setup_org_with_owner,
    unique_email,
    unique_name,
)


async def _seed_professional_and_customer(org_id: int) -> tuple[int, int]:
    """Inserts a minimal professional and customer for FK satisfaction."""
    async with db_module.engine.begin() as conn:
        prof_res = await conn.execute(
            text(
                """
                INSERT INTO professionals (organization_id, name, buffer_time_minutes, is_active)
                VALUES (:org_id, :name, 0, TRUE)
                """
            ),
            {"org_id": org_id, "name": unique_name("Prof")},
        )
        professional_id = prof_res.lastrowid

        cust_res = await conn.execute(
            text(
                """
                INSERT INTO customers (organization_id, name, email, phone, is_active)
                VALUES (:org_id, :name, :email, '11999999999', TRUE)
                """
            ),
            {
                "org_id": org_id,
                "name": unique_name("Customer"),
                "email": unique_email(),
            },
        )
        customer_id = cust_res.lastrowid

    return professional_id, customer_id


@pytest.mark.asyncio
@pytest.mark.parametrize("second_status", ["IN_QUEUE", "OFFERED"])
async def test_waitlist_blocks_duplicate_active_entry_for_same_slot(
    client, second_status
):
    """
    Verifies that uq_waitlist_active_customer_slot prevents a customer from having
    more than one active entry (IN_QUEUE or OFFERED) for the same slot.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    org_id = data["org"]["id"]
    professional_id, customer_id = await _seed_professional_and_customer(org_id)

    slot_start = datetime(2026, 12, 20, 10, 0, 0)
    joined_at = datetime(2026, 12, 14, 12, 0, 0)

    insert_sql = text(
        """
        INSERT INTO waitlist_entries (
            org_id, professional_id, start_at, customer_id, status, joined_at
        )
        VALUES (
            :org_id, :professional_id, :start_at, :customer_id, :status, :joined_at
        )
        """
    )

    # First active entry succeeds
    async with db_module.engine.begin() as conn:
        await conn.execute(
            insert_sql,
            {
                "org_id": org_id,
                "professional_id": professional_id,
                "start_at": slot_start,
                "customer_id": customer_id,
                "status": "IN_QUEUE",
                "joined_at": joined_at,
            },
        )

    # Second active entry for the exact same customer & slot must fail with 1062
    with pytest.raises(IntegrityError) as exc_info:
        async with db_module.engine.begin() as conn:
            await conn.execute(
                insert_sql,
                {
                    "org_id": org_id,
                    "professional_id": professional_id,
                    "start_at": slot_start,
                    "customer_id": customer_id,
                    "status": second_status,
                    "joined_at": joined_at,
                },
            )

    assert "1062" in str(
        exc_info.value.orig
    ) or "uq_waitlist_active_customer_slot" in str(exc_info.value.orig)


@pytest.mark.asyncio
@pytest.mark.parametrize("closed_status", ["CONFIRMED", "CLOSED", "CANCELLED"])
async def test_waitlist_allows_new_active_entry_when_previous_is_inactive(
    client, closed_status
):
    """
    Verifies that historical inactive rows (CONFIRMED, CLOSED, CANCELLED) do not block
    a new active entry for the same customer and slot.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    org_id = data["org"]["id"]
    professional_id, customer_id = await _seed_professional_and_customer(org_id)

    slot_start = datetime(2026, 12, 20, 11, 0, 0)
    joined_at = datetime(2026, 12, 14, 12, 0, 0)

    insert_sql = text(
        """
        INSERT INTO waitlist_entries (
            org_id, professional_id, start_at, customer_id, status, joined_at
        )
        VALUES (
            :org_id, :professional_id, :start_at, :customer_id, :status, :joined_at
        )
        """
    )

    async with db_module.engine.begin() as conn:
        # Historical inactive row
        await conn.execute(
            insert_sql,
            {
                "org_id": org_id,
                "professional_id": professional_id,
                "start_at": slot_start,
                "customer_id": customer_id,
                "status": closed_status,
                "joined_at": joined_at,
            },
        )
        # New active row for the same customer and slot must succeed
        await conn.execute(
            insert_sql,
            {
                "org_id": org_id,
                "professional_id": professional_id,
                "start_at": slot_start,
                "customer_id": customer_id,
                "status": "IN_QUEUE",
                "joined_at": joined_at,
            },
        )
