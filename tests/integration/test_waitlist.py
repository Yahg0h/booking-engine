"""
Integration tests for /v1/waitlist routes.
"""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import text

import app.database as db_module
from app.api.v1.services import waitlist_service
from app.api.v1.services.professional_locks import lock_professionals
from app.api.v1.services.waitlist_rules import SlotState, resolve_slot_status
from tests.conftest import (
    api_create_staff,
    api_login_headers,
    api_register_root,
    setup_org_with_owner,
    unique_email,
    unique_name,
)


async def _create_future_appointment(
    *,
    org_id: int,
    customer_id: int,
    professional_id: int,
    procedure_id: int,
    start_at_naive: datetime,
) -> int:
    end_at_naive = start_at_naive + timedelta(minutes=30)
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO appointments (
                    organization_id, customer_id, professional_id, procedure_id,
                    start_at, end_at, status
                )
                VALUES (
                    :org_id, :cust_id, :prof_id, :proc_id,
                    :start_at, :end_at, 'SCHEDULED'
                )
                """
            ),
            {
                "org_id": org_id,
                "cust_id": customer_id,
                "prof_id": professional_id,
                "proc_id": procedure_id,
                "start_at": start_at_naive,
                "end_at": end_at_naive,
            },
        )
        q = await conn.execute(
            text(
                "SELECT id FROM appointments WHERE organization_id = :org_id ORDER BY id DESC LIMIT 1"
            ),
            {"org_id": org_id},
        )
        return q.scalar()


async def _occupy_slot_with_other_customer(
    *,
    org_id: int,
    professional_id: int,
    procedure_id: int,
    start_at_naive: datetime,
) -> int:
    """Creates a secondary customer and books an active appointment so the slot is CONFIRMED."""
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO customers (organization_id, name, email, phone, is_active)
                VALUES (:org_id, :name, :email, '11911111111', TRUE)
                """
            ),
            {"org_id": org_id, "name": unique_name("Holder"), "email": unique_email()},
        )
        holder_q = await conn.execute(
            text(
                "SELECT id FROM customers WHERE organization_id = :org_id ORDER BY id DESC LIMIT 1"
            ),
            {"org_id": org_id},
        )
        holder_id = holder_q.scalar()

    return await _create_future_appointment(
        org_id=org_id,
        customer_id=holder_id,
        professional_id=professional_id,
        procedure_id=procedure_id,
        start_at_naive=start_at_naive,
    )


async def _seed_waitlist_fixtures(
    org_id: int,
    *,
    prof_active: bool = True,
    cust_active: bool = True,
) -> dict:
    """Inserts a professional, procedure, and customer directly for waitlist tests."""
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO professionals (organization_id, name, buffer_time_minutes, is_active)
                VALUES (:org_id, :name, 0, :is_active)
                """
            ),
            {"org_id": org_id, "name": unique_name("Prof"), "is_active": prof_active},
        )
        prof_id_q = await conn.execute(
            text(
                "SELECT id FROM professionals WHERE organization_id = :org_id ORDER BY id DESC LIMIT 1"
            ),
            {"org_id": org_id},
        )
        professional_id = prof_id_q.scalar()

        await conn.execute(
            text(
                """
                INSERT INTO procedures (organization_id, name, duration_minutes, price, is_active)
                VALUES (:org_id, :name, 30, 100.00, TRUE)
                """
            ),
            {"org_id": org_id, "name": unique_name("Proc")},
        )
        proc_id_q = await conn.execute(
            text(
                "SELECT id FROM procedures WHERE organization_id = :org_id ORDER BY id DESC LIMIT 1"
            ),
            {"org_id": org_id},
        )
        procedure_id = proc_id_q.scalar()

        await conn.execute(
            text(
                """
                INSERT INTO customers (organization_id, name, email, phone, is_active)
                VALUES (:org_id, :name, :email, '11999999999', :is_active)
                """
            ),
            {
                "org_id": org_id,
                "name": unique_name("Customer"),
                "email": unique_email(),
                "is_active": cust_active,
            },
        )
        cust_id_q = await conn.execute(
            text(
                "SELECT id FROM customers WHERE organization_id = :org_id ORDER BY id DESC LIMIT 1"
            ),
            {"org_id": org_id},
        )
        customer_id = cust_id_q.scalar()

    return {
        "professional_id": professional_id,
        "procedure_id": procedure_id,
        "customer_id": customer_id,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["OWNER", "STAFF"])
async def test_create_waitlist_entry_success_as_owner_and_staff(client, role):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)

    if role == "OWNER":
        actor_headers = data["owner_headers"]
        actor_id = data["owner"]["id"]
    else:
        staff = await api_create_staff(client, data["owner_headers"], data["org"]["id"])
        actor_headers = await api_login_headers(
            client, staff["email"], staff["password"]
        )
        actor_id = staff["id"]

    seeded = await _seed_waitlist_fixtures(data["org"]["id"])
    await _occupy_slot_with_other_customer(
        org_id=data["org"]["id"],
        professional_id=seeded["professional_id"],
        procedure_id=seeded["procedure_id"],
        start_at_naive=datetime(2026, 12, 25, 10, 0, 0),
    )

    response = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded["professional_id"],
            "customer_id": seeded["customer_id"],
            "start_at": "2026-12-25T10:00:00Z",
        },
        headers=actor_headers,
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["org_id"] == data["org"]["id"]
    assert body["professional_id"] == seeded["professional_id"]
    assert body["customer_id"] == seeded["customer_id"]
    assert body["status"] == "IN_QUEUE"
    assert body["attempts"] == 0
    assert body["unseen_expirations"] == 0
    assert body["next_offer_at"] is None
    assert body["viewed_at"] is None
    assert body["expires_at"] is None
    assert body["exit_reason"] is None
    assert body["notified_at"] is None

    # Verify audit log entry was persisted
    async with db_module.engine.connect() as conn:
        audit_q = await conn.execute(
            text(
                """
                SELECT organization_id, actor_user_id, action, entity_type, entity_id
                FROM audit_logs
                WHERE entity_type = 'WAITLIST_ENTRY' AND entity_id = :entry_id
                ORDER BY id DESC LIMIT 1
                """
            ),
            {"entry_id": body["id"]},
        )
        audit_row = audit_q.mappings().one_or_none()

    assert audit_row is not None
    assert audit_row["organization_id"] == data["org"]["id"]
    assert audit_row["actor_user_id"] == actor_id
    assert audit_row["action"] == "CREATE"


@pytest.mark.asyncio
async def test_create_waitlist_entry_root_returns_403(client):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded = await _seed_waitlist_fixtures(data["org"]["id"])

    response = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded["professional_id"],
            "customer_id": seeded["customer_id"],
            "start_at": "2026-12-25T10:00:00Z",
        },
        headers=root_headers,
    )

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_create_waitlist_entry_professional_from_other_org_returns_403(client):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    org_a = await setup_org_with_owner(client, root_headers)
    org_b = await setup_org_with_owner(client, root_headers)

    staff_a = await api_create_staff(client, org_a["owner_headers"], org_a["org"]["id"])
    staff_a_headers = await api_login_headers(
        client, staff_a["email"], staff_a["password"]
    )

    seeded_a = await _seed_waitlist_fixtures(org_a["org"]["id"])
    seeded_b = await _seed_waitlist_fixtures(org_b["org"]["id"])

    response = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded_b["professional_id"],
            "customer_id": seeded_a["customer_id"],
            "start_at": "2026-12-25T10:00:00Z",
        },
        headers=staff_a_headers,
    )

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_create_waitlist_entry_customer_from_other_org_returns_403(client):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    org_a = await setup_org_with_owner(client, root_headers)
    org_b = await setup_org_with_owner(client, root_headers)

    staff_a = await api_create_staff(client, org_a["owner_headers"], org_a["org"]["id"])
    staff_a_headers = await api_login_headers(
        client, staff_a["email"], staff_a["password"]
    )

    seeded_a = await _seed_waitlist_fixtures(org_a["org"]["id"])
    seeded_b = await _seed_waitlist_fixtures(org_b["org"]["id"])

    response = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded_a["professional_id"],
            "customer_id": seeded_b["customer_id"],
            "start_at": "2026-12-25T10:00:00Z",
        },
        headers=staff_a_headers,
    )

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_create_waitlist_entry_nonexistent_professional_returns_404(client):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded = await _seed_waitlist_fixtures(data["org"]["id"])

    response = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": 999999,
            "customer_id": seeded["customer_id"],
            "start_at": "2026-12-25T10:00:00Z",
        },
        headers=data["owner_headers"],
    )

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_create_waitlist_entry_naive_datetime_returns_422(client):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded = await _seed_waitlist_fixtures(data["org"]["id"])

    response = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded["professional_id"],
            "customer_id": seeded["customer_id"],
            "start_at": "2026-12-25T10:00:00",
        },
        headers=data["owner_headers"],
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_create_waitlist_entry_inactive_professional_returns_422(client):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded = await _seed_waitlist_fixtures(data["org"]["id"], prof_active=False)

    response = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded["professional_id"],
            "customer_id": seeded["customer_id"],
            "start_at": "2026-12-25T10:00:00Z",
        },
        headers=data["owner_headers"],
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_create_waitlist_entry_inactive_customer_returns_422(client):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded = await _seed_waitlist_fixtures(data["org"]["id"], cust_active=False)

    response = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded["professional_id"],
            "customer_id": seeded["customer_id"],
            "start_at": "2026-12-25T10:00:00Z",
        },
        headers=data["owner_headers"],
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_create_waitlist_entry_cancelled_schedule_returns_422(client):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded = await _seed_waitlist_fixtures(data["org"]["id"])

    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO blackouts (professional_id, start_at, end_at, reason, status)
                VALUES (:prof_id, '2026-12-25 08:00:00', '2026-12-25 18:00:00', 'Cancelled schedule', 'ACCEPTED')
                """
            ),
            {"prof_id": seeded["professional_id"]},
        )

    response = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded["professional_id"],
            "customer_id": seeded["customer_id"],
            "start_at": "2026-12-25T10:00:00Z",
        },
        headers=data["owner_headers"],
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_create_waitlist_entry_existing_appointment_returns_409(client):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded = await _seed_waitlist_fixtures(data["org"]["id"])

    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO appointments (
                    organization_id, customer_id, professional_id, procedure_id,
                    start_at, end_at, status
                )
                VALUES (
                    :org_id, :cust_id, :prof_id, :proc_id,
                    '2026-12-25 10:00:00', '2026-12-25 10:30:00', 'SCHEDULED'
                )
                """
            ),
            {
                "org_id": data["org"]["id"],
                "cust_id": seeded["customer_id"],
                "prof_id": seeded["professional_id"],
                "proc_id": seeded["procedure_id"],
            },
        )

    response = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded["professional_id"],
            "customer_id": seeded["customer_id"],
            "start_at": "2026-12-25T10:00:00Z",
        },
        headers=data["owner_headers"],
    )

    assert response.status_code == 409


@pytest.mark.asyncio
async def test_create_waitlist_entry_cancelled_appointment_does_not_block(client):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded = await _seed_waitlist_fixtures(data["org"]["id"])

    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO appointments (
                    organization_id, customer_id, professional_id, procedure_id,
                    start_at, end_at, status
                )
                VALUES (
                    :org_id, :cust_id, :prof_id, :proc_id,
                    '2026-12-25 10:00:00', '2026-12-25 10:30:00', 'CANCELLED'
                )
                """
            ),
            {
                "org_id": data["org"]["id"],
                "cust_id": seeded["customer_id"],
                "prof_id": seeded["professional_id"],
                "proc_id": seeded["procedure_id"],
            },
        )

    response = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded["professional_id"],
            "customer_id": seeded["customer_id"],
            "start_at": "2026-12-25T10:00:00Z",
        },
        headers=data["owner_headers"],
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_create_waitlist_entry_duplicate_active_entry_returns_409(client):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded = await _seed_waitlist_fixtures(data["org"]["id"])
    await _occupy_slot_with_other_customer(
        org_id=data["org"]["id"],
        professional_id=seeded["professional_id"],
        procedure_id=seeded["procedure_id"],
        start_at_naive=datetime(2026, 12, 25, 10, 0, 0),
    )
    payload = {
        "professional_id": seeded["professional_id"],
        "customer_id": seeded["customer_id"],
        "start_at": "2026-12-25T10:00:00Z",
    }

    first = await client.post(
        "/v1/waitlist", json=payload, headers=data["owner_headers"]
    )
    assert first.status_code == 201

    second = await client.post(
        "/v1/waitlist", json=payload, headers=data["owner_headers"]
    )
    assert second.status_code == 409


@pytest.mark.asyncio
async def test_create_waitlist_entry_concurrent_race_one_succeeds_one_returns_409(
    client,
):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded = await _seed_waitlist_fixtures(data["org"]["id"])
    await _occupy_slot_with_other_customer(
        org_id=data["org"]["id"],
        professional_id=seeded["professional_id"],
        procedure_id=seeded["procedure_id"],
        start_at_naive=datetime(2026, 12, 25, 11, 0, 0),
    )
    payload = {
        "professional_id": seeded["professional_id"],
        "customer_id": seeded["customer_id"],
        "start_at": "2026-12-25T11:00:00Z",
    }

    resp_1, resp_2 = await asyncio.gather(
        client.post("/v1/waitlist", json=payload, headers=data["owner_headers"]),
        client.post("/v1/waitlist", json=payload, headers=data["owner_headers"]),
    )

    statuses = sorted([resp_1.status_code, resp_2.status_code])
    assert statuses == [201, 409]

    # Verify database has exactly 1 persisted row for this customer and slot
    async with db_module.engine.connect() as conn:
        count_q = await conn.execute(
            text(
                """
                SELECT COUNT(*) FROM waitlist_entries
                WHERE org_id = :org_id
                AND professional_id = :prof_id
                AND customer_id = :cust_id
                AND start_at = '2026-12-25 11:00:00'
                """
            ),
            {
                "org_id": data["org"]["id"],
                "prof_id": seeded["professional_id"],
                "cust_id": seeded["customer_id"],
            },
        )
        assert count_q.scalar() == 1


@pytest.mark.asyncio
async def test_remove_waitlist_entry_in_queue_preserves_others_and_frees_slot(client):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    staff = await api_create_staff(client, data["owner_headers"], data["org"]["id"])
    staff_headers = await api_login_headers(client, staff["email"], staff["password"])

    seeded_1 = await _seed_waitlist_fixtures(data["org"]["id"])
    await _occupy_slot_with_other_customer(
        org_id=data["org"]["id"],
        professional_id=seeded_1["professional_id"],
        procedure_id=seeded_1["procedure_id"],
        start_at_naive=datetime(2026, 12, 26, 10, 0, 0),
    )
    # Create second customer under same org
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO customers (organization_id, name, email, phone, is_active)
                VALUES (:org_id, :name, :email, '11988888888', TRUE)
                """
            ),
            {
                "org_id": data["org"]["id"],
                "name": unique_name("Customer2"),
                "email": unique_email(),
            },
        )
        cust2_q = await conn.execute(
            text(
                "SELECT id FROM customers WHERE organization_id = :org_id ORDER BY id DESC LIMIT 1"
            ),
            {"org_id": data["org"]["id"]},
        )
        customer_2_id = cust2_q.scalar()

    slot_iso = "2026-12-26T10:00:00Z"
    resp_1 = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded_1["professional_id"],
            "customer_id": seeded_1["customer_id"],
            "start_at": slot_iso,
        },
        headers=staff_headers,
    )
    resp_2 = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded_1["professional_id"],
            "customer_id": customer_2_id,
            "start_at": slot_iso,
        },
        headers=staff_headers,
    )
    assert resp_1.status_code == 201
    assert resp_2.status_code == 201
    entry_1 = resp_1.json()
    entry_2 = resp_2.json()

    # Remove first entry
    remove_resp_1 = await client.post(
        f"/v1/waitlist/{entry_1['id']}/remove",
        headers=staff_headers,
    )
    assert remove_resp_1.status_code == 200
    removed_body = remove_resp_1.json()
    assert removed_body["status"] == "CANCELLED"
    assert removed_body["exit_reason"] == "REMOVED_BY_ORGANIZATION"

    # Second entry remains IN_QUEUE with joined_at untouched
    async with db_module.engine.connect() as conn:
        rows_q = await conn.execute(
            text(
                "SELECT * FROM waitlist_entries WHERE id IN (:id1, :id2) ORDER BY id ASC"
            ),
            {"id1": entry_1["id"], "id2": entry_2["id"]},
        )
        rows = [dict(r) for r in rows_q.mappings().all()]

        audit_q = await conn.execute(
            text(
                """
                SELECT action, entity_type, entity_id
                FROM audit_logs
                WHERE entity_type = 'WAITLIST_ENTRY' AND entity_id = :id AND action = 'REMOVE'
                """
            ),
            {"id": entry_1["id"]},
        )
        audit_row = audit_q.mappings().one_or_none()

    assert rows[1]["status"] == "IN_QUEUE"
    assert rows[1]["joined_at"].isoformat() == entry_2["joined_at"]
    assert audit_row is not None

    # Remove second entry -> no active entries left -> slot returns to FREE
    remove_resp_2 = await client.post(
        f"/v1/waitlist/{entry_2['id']}/remove",
        headers=staff_headers,
    )
    assert remove_resp_2.status_code == 200

    async with db_module.engine.connect() as conn:
        all_slot_q = await conn.execute(
            text(
                """
                SELECT * FROM waitlist_entries
                WHERE org_id = :org_id AND professional_id = :prof_id AND start_at = '2026-12-26 10:00:00'
                """
            ),
            {"org_id": data["org"]["id"], "prof_id": seeded_1["professional_id"]},
        )
        all_slot_entries = [dict(r) for r in all_slot_q.mappings().all()]

    assert resolve_slot_status(all_slot_entries) == SlotState.FREE


@pytest.mark.asyncio
async def test_remove_waitlist_entry_offered_returns_422_and_does_not_modify_db(client):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded = await _seed_waitlist_fixtures(data["org"]["id"])
    await _occupy_slot_with_other_customer(
        org_id=data["org"]["id"],
        professional_id=seeded["professional_id"],
        procedure_id=seeded["procedure_id"],
        start_at_naive=datetime(2026, 12, 26, 11, 0, 0),
    )

    create_resp = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded["professional_id"],
            "customer_id": seeded["customer_id"],
            "start_at": "2026-12-26T11:00:00Z",
        },
        headers=data["owner_headers"],
    )
    entry_id = create_resp.json()["id"]

    # Force entry into OFFERED state
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                UPDATE waitlist_entries
                SET status = 'OFFERED', expires_at = '2026-12-26 11:15:00'
                WHERE id = :id
                """
            ),
            {"id": entry_id},
        )

    remove_resp = await client.post(
        f"/v1/waitlist/{entry_id}/remove",
        headers=data["owner_headers"],
    )
    assert remove_resp.status_code == 422

    # Confirm DB row was completely untouched
    async with db_module.engine.connect() as conn:
        row_q = await conn.execute(
            text(
                "SELECT status, exit_reason, expires_at FROM waitlist_entries WHERE id = :id"
            ),
            {"id": entry_id},
        )
        row = row_q.mappings().one()

    assert row["status"] == "OFFERED"
    assert row["exit_reason"] is None
    assert row["expires_at"] is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_status", ["CLOSED", "CANCELLED", "CONFIRMED"])
async def test_remove_waitlist_entry_already_terminal_returns_409(
    client, terminal_status
):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded = await _seed_waitlist_fixtures(data["org"]["id"])
    await _occupy_slot_with_other_customer(
        org_id=data["org"]["id"],
        professional_id=seeded["professional_id"],
        procedure_id=seeded["procedure_id"],
        start_at_naive=datetime(2026, 12, 26, 12, 0, 0),
    )

    create_resp = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded["professional_id"],
            "customer_id": seeded["customer_id"],
            "start_at": "2026-12-26T12:00:00Z",
        },
        headers=data["owner_headers"],
    )
    entry_id = create_resp.json()["id"]

    async with db_module.engine.begin() as conn:
        await conn.execute(
            text("UPDATE waitlist_entries SET status = :status WHERE id = :id"),
            {"status": terminal_status, "id": entry_id},
        )

    remove_resp = await client.post(
        f"/v1/waitlist/{entry_id}/remove",
        headers=data["owner_headers"],
    )
    assert remove_resp.status_code == 409


@pytest.mark.asyncio
async def test_remove_waitlist_entry_staff_from_other_org_returns_404(client):
    """
    Staff from org A cannot remove an entry from org B (cross-tenant lookup returns 404
    to avoid leaking existence across organizations).
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    org_a = await setup_org_with_owner(client, root_headers)
    org_b = await setup_org_with_owner(client, root_headers)

    staff_a = await api_create_staff(client, org_a["owner_headers"], org_a["org"]["id"])
    staff_a_headers = await api_login_headers(
        client, staff_a["email"], staff_a["password"]
    )

    seeded_b = await _seed_waitlist_fixtures(org_b["org"]["id"])
    await _occupy_slot_with_other_customer(
        org_id=org_b["org"]["id"],
        professional_id=seeded_b["professional_id"],
        procedure_id=seeded_b["procedure_id"],
        start_at_naive=datetime(2026, 12, 26, 13, 0, 0),
    )
    create_b = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded_b["professional_id"],
            "customer_id": seeded_b["customer_id"],
            "start_at": "2026-12-26T13:00:00Z",
        },
        headers=org_b["owner_headers"],
    )
    entry_b_id = create_b.json()["id"]

    remove_resp = await client.post(
        f"/v1/waitlist/{entry_b_id}/remove",
        headers=staff_a_headers,
    )
    assert remove_resp.status_code == 404


@pytest.mark.asyncio
async def test_remove_waitlist_entry_nonexistent_returns_404(client):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)

    remove_resp = await client.post(
        "/v1/waitlist/999999/remove",
        headers=data["owner_headers"],
    )
    assert remove_resp.status_code == 404


@pytest.mark.asyncio
async def test_remove_waitlist_entry_root_returns_403(client):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded = await _seed_waitlist_fixtures(data["org"]["id"])
    await _occupy_slot_with_other_customer(
        org_id=data["org"]["id"],
        professional_id=seeded["professional_id"],
        procedure_id=seeded["procedure_id"],
        start_at_naive=datetime(2026, 12, 26, 14, 0, 0),
    )

    create_resp = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded["professional_id"],
            "customer_id": seeded["customer_id"],
            "start_at": "2026-12-26T14:00:00Z",
        },
        headers=data["owner_headers"],
    )
    entry_id = create_resp.json()["id"]

    remove_resp = await client.post(
        f"/v1/waitlist/{entry_id}/remove",
        headers=root_headers,
    )
    assert remove_resp.status_code == 403


@pytest.mark.asyncio
async def test_remove_waitlist_entry_twice_returns_409_on_second_attempt(client):
    """
    After a successful removal (status becomes CANCELLED), a second removal attempt
    on the same entry ID must be rejected with 409 Conflict.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded = await _seed_waitlist_fixtures(data["org"]["id"])
    await _occupy_slot_with_other_customer(
        org_id=data["org"]["id"],
        professional_id=seeded["professional_id"],
        procedure_id=seeded["procedure_id"],
        start_at_naive=datetime(2026, 12, 26, 15, 0, 0),
    )

    create_resp = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded["professional_id"],
            "customer_id": seeded["customer_id"],
            "start_at": "2026-12-26T15:00:00Z",
        },
        headers=data["owner_headers"],
    )
    entry_id = create_resp.json()["id"]

    first_remove = await client.post(
        f"/v1/waitlist/{entry_id}/remove",
        headers=data["owner_headers"],
    )
    assert first_remove.status_code == 200

    second_remove = await client.post(
        f"/v1/waitlist/{entry_id}/remove",
        headers=data["owner_headers"],
    )
    assert second_remove.status_code == 409


@pytest.mark.asyncio
async def test_cancel_appointment_offers_next_eligible_in_waitlist_and_logs_audit(
    client,
):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded = await _seed_waitlist_fixtures(data["org"]["id"])

    # Second customer to hold the initial appointment
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO customers (organization_id, name, email, phone, is_active)
                VALUES (:org_id, :name, :email, '11977777777', TRUE)
                """
            ),
            {
                "org_id": data["org"]["id"],
                "name": unique_name("Holder"),
                "email": unique_email(),
            },
        )
        holder_q = await conn.execute(
            text(
                "SELECT id FROM customers WHERE organization_id = :org_id ORDER BY id DESC LIMIT 1"
            ),
            {"org_id": data["org"]["id"]},
        )
        holder_customer_id = holder_q.scalar()

    slot_utc = datetime.now(UTC).replace(microsecond=0) + timedelta(days=5)
    slot_naive = slot_utc.replace(tzinfo=None)

    appt_id = await _create_future_appointment(
        org_id=data["org"]["id"],
        customer_id=holder_customer_id,
        professional_id=seeded["professional_id"],
        procedure_id=seeded["procedure_id"],
        start_at_naive=slot_naive,
    )

    wl_resp = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded["professional_id"],
            "customer_id": seeded["customer_id"],
            "start_at": slot_utc.isoformat(),
        },
        headers=data["owner_headers"],
    )
    assert wl_resp.status_code == 201
    entry_id = wl_resp.json()["id"]

    cancel_resp = await client.delete(
        f"/v1/appointments/{appt_id}",
        headers=data["owner_headers"],
    )
    assert cancel_resp.status_code == 200

    async with db_module.engine.connect() as conn:
        wl_q = await conn.execute(
            text(
                "SELECT status, expires_at, viewed_at FROM waitlist_entries WHERE id = :id"
            ),
            {"id": entry_id},
        )
        wl_row = wl_q.mappings().one()

        audit_q = await conn.execute(
            text(
                """
                SELECT actor_user_id, action, entity_type, entity_id
                FROM audit_logs
                WHERE entity_type = 'WAITLIST_ENTRY' AND entity_id = :id AND action = 'OFFER'
                """
            ),
            {"id": entry_id},
        )
        audit_row = audit_q.mappings().one_or_none()

    assert wl_row["status"] == "OFFERED"
    assert wl_row["expires_at"] is not None
    assert wl_row["viewed_at"] is None
    assert audit_row is not None
    assert audit_row["actor_user_id"] == data["owner"]["id"]


@pytest.mark.asyncio
async def test_cancel_appointment_with_empty_waitlist_succeeds_without_offer(client):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded = await _seed_waitlist_fixtures(data["org"]["id"])

    slot_utc = datetime.now(UTC).replace(microsecond=0) + timedelta(days=5)
    appt_id = await _create_future_appointment(
        org_id=data["org"]["id"],
        customer_id=seeded["customer_id"],
        professional_id=seeded["professional_id"],
        procedure_id=seeded["procedure_id"],
        start_at_naive=slot_utc.replace(tzinfo=None),
    )

    cancel_resp = await client.delete(
        f"/v1/appointments/{appt_id}",
        headers=data["owner_headers"],
    )
    assert cancel_resp.status_code == 200


@pytest.mark.asyncio
async def test_cancel_appointment_when_all_entries_in_cooldown_makes_no_offer(client):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded = await _seed_waitlist_fixtures(data["org"]["id"])

    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO customers (organization_id, name, email, phone, is_active)
                VALUES (:org_id, :name, :email, '11966666666', TRUE)
                """
            ),
            {
                "org_id": data["org"]["id"],
                "name": unique_name("Holder2"),
                "email": unique_email(),
            },
        )
        holder_q = await conn.execute(
            text(
                "SELECT id FROM customers WHERE organization_id = :org_id ORDER BY id DESC LIMIT 1"
            ),
            {"org_id": data["org"]["id"]},
        )
        holder_id = holder_q.scalar()

    slot_utc = datetime.now(UTC).replace(microsecond=0) + timedelta(days=5)
    slot_naive = slot_utc.replace(tzinfo=None)
    appt_id = await _create_future_appointment(
        org_id=data["org"]["id"],
        customer_id=holder_id,
        professional_id=seeded["professional_id"],
        procedure_id=seeded["procedure_id"],
        start_at_naive=slot_naive,
    )

    wl_resp = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded["professional_id"],
            "customer_id": seeded["customer_id"],
            "start_at": slot_utc.isoformat(),
        },
        headers=data["owner_headers"],
    )
    entry_id = wl_resp.json()["id"]

    # Put entry in future cooldown
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text("UPDATE waitlist_entries SET next_offer_at = :future WHERE id = :id"),
            {
                "future": datetime.now(UTC).replace(tzinfo=None)
                + timedelta(minutes=10),
                "id": entry_id,
            },
        )

    cancel_resp = await client.delete(
        f"/v1/appointments/{appt_id}", headers=data["owner_headers"]
    )
    assert cancel_resp.status_code == 200

    async with db_module.engine.connect() as conn:
        status_q = await conn.execute(
            text("SELECT status FROM waitlist_entries WHERE id = :id"),
            {"id": entry_id},
        )
        assert status_q.scalar() == "IN_QUEUE"


@pytest.mark.asyncio
async def test_cancel_appointment_when_slot_already_has_offer_does_not_create_second_offer(
    client,
):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded_1 = await _seed_waitlist_fixtures(data["org"]["id"])
    seeded_2 = await _seed_waitlist_fixtures(data["org"]["id"])

    slot_utc = datetime.now(UTC).replace(microsecond=0) + timedelta(days=5)
    slot_naive = slot_utc.replace(tzinfo=None)
    appt_id = await _create_future_appointment(
        org_id=data["org"]["id"],
        customer_id=seeded_2["customer_id"],
        professional_id=seeded_1["professional_id"],
        procedure_id=seeded_1["procedure_id"],
        start_at_naive=slot_naive,
    )

    # Insert an already OFFERED entry + an eligible IN_QUEUE entry
    async with db_module.engine.begin() as conn:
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
                "org_id": data["org"]["id"],
                "prof_id": seeded_1["professional_id"],
                "start_at": slot_naive,
                "cust_id": seeded_1["customer_id"],
                "joined": slot_naive - timedelta(hours=2),
                "expires": datetime.now(UTC).replace(tzinfo=None)
                + timedelta(minutes=10),
            },
        )
        await conn.execute(
            text(
                """
                INSERT INTO waitlist_entries (
                    org_id, professional_id, start_at, customer_id, status, joined_at
                )
                VALUES (
                    :org_id, :prof_id, :start_at, :cust_id, 'IN_QUEUE', :joined
                )
                """
            ),
            {
                "org_id": data["org"]["id"],
                "prof_id": seeded_1["professional_id"],
                "start_at": slot_naive,
                "cust_id": seeded_2["customer_id"],
                "joined": slot_naive - timedelta(hours=1),
            },
        )

    cancel_resp = await client.delete(
        f"/v1/appointments/{appt_id}", headers=data["owner_headers"]
    )
    assert cancel_resp.status_code == 200

    async with db_module.engine.connect() as conn:
        offered_count_q = await conn.execute(
            text(
                """
                SELECT COUNT(*) FROM waitlist_entries
                WHERE org_id = :org_id AND professional_id = :prof_id
                AND start_at = :start_at AND status = 'OFFERED'
                """
            ),
            {
                "org_id": data["org"]["id"],
                "prof_id": seeded_1["professional_id"],
                "start_at": slot_naive,
            },
        )
        assert offered_count_q.scalar() == 1


@pytest.mark.asyncio
async def test_cancel_appointment_rolls_back_when_waitlist_offer_fails_mid_transaction(
    client,
):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded = await _seed_waitlist_fixtures(data["org"]["id"])

    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO customers (organization_id, name, email, phone, is_active)
                VALUES (:org_id, :name, :email, '11955555555', TRUE)
                """
            ),
            {
                "org_id": data["org"]["id"],
                "name": unique_name("Holder3"),
                "email": unique_email(),
            },
        )
        holder_q = await conn.execute(
            text(
                "SELECT id FROM customers WHERE organization_id = :org_id ORDER BY id DESC LIMIT 1"
            ),
            {"org_id": data["org"]["id"]},
        )
        holder_id = holder_q.scalar()

    slot_utc = datetime.now(UTC).replace(microsecond=0) + timedelta(days=5)
    slot_naive = slot_utc.replace(tzinfo=None)
    appt_id = await _create_future_appointment(
        org_id=data["org"]["id"],
        customer_id=holder_id,
        professional_id=seeded["professional_id"],
        procedure_id=seeded["procedure_id"],
        start_at_naive=slot_naive,
    )

    await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded["professional_id"],
            "customer_id": seeded["customer_id"],
            "start_at": slot_utc.isoformat(),
        },
        headers=data["owner_headers"],
    )

    with (
        pytest.raises(RuntimeError, match="Simulated mid-transaction failure"),
        patch.object(
            waitlist_service,
            "build_waitlist_offer",
            side_effect=RuntimeError("Simulated mid-transaction failure"),
        ),
    ):
        await client.delete(
            f"/v1/appointments/{appt_id}", headers=data["owner_headers"]
        )

    # Appointment must remain SCHEDULED due to atomic rollback
    async with db_module.engine.connect() as conn:
        appt_status_q = await conn.execute(
            text("SELECT status FROM appointments WHERE id = :id"),
            {"id": appt_id},
        )
        assert appt_status_q.scalar() == "SCHEDULED"


@pytest.mark.asyncio
async def test_create_waitlist_entry_on_free_slot_returns_422(client):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded = await _seed_waitlist_fixtures(data["org"]["id"])

    response = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded["professional_id"],
            "customer_id": seeded["customer_id"],
            "start_at": "2026-12-25T10:00:00Z",
        },
        headers=data["owner_headers"],
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_cancel_appointment_when_schedule_is_cancelled_makes_no_offer(client):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded = await _seed_waitlist_fixtures(data["org"]["id"])

    slot_utc = datetime.now(UTC).replace(microsecond=0) + timedelta(days=5)
    slot_naive = slot_utc.replace(tzinfo=None)
    appt_id = await _occupy_slot_with_other_customer(
        org_id=data["org"]["id"],
        professional_id=seeded["professional_id"],
        procedure_id=seeded["procedure_id"],
        start_at_naive=slot_naive,
    )

    wl_resp = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded["professional_id"],
            "customer_id": seeded["customer_id"],
            "start_at": slot_utc.isoformat(),
        },
        headers=data["owner_headers"],
    )
    assert wl_resp.status_code == 201
    entry_id = wl_resp.json()["id"]

    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO blackouts (professional_id, start_at, end_at, reason, status)
                VALUES (:prof_id, :b_start, :b_end, 'Schedule cancelled', 'ACCEPTED')
                """
            ),
            {
                "prof_id": seeded["professional_id"],
                "b_start": slot_naive - timedelta(hours=1),
                "b_end": slot_naive + timedelta(hours=1),
            },
        )

    cancel_resp = await client.delete(
        f"/v1/appointments/{appt_id}", headers=data["owner_headers"]
    )
    assert cancel_resp.status_code == 200

    async with db_module.engine.connect() as conn:
        status_q = await conn.execute(
            text("SELECT status FROM waitlist_entries WHERE id = :id"),
            {"id": entry_id},
        )
        assert status_q.scalar() == "IN_QUEUE"


@pytest.mark.asyncio
async def test_concurrent_cancel_appointment_and_join_waitlist_never_leaves_in_queue_on_free_slot(
    client,
):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded = await _seed_waitlist_fixtures(data["org"]["id"])

    slot_utc = datetime.now(UTC).replace(microsecond=0) + timedelta(days=5)
    slot_naive = slot_utc.replace(tzinfo=None)
    appt_id = await _occupy_slot_with_other_customer(
        org_id=data["org"]["id"],
        professional_id=seeded["professional_id"],
        procedure_id=seeded["procedure_id"],
        start_at_naive=slot_naive,
    )

    cancel_resp, join_resp = await asyncio.gather(
        client.delete(f"/v1/appointments/{appt_id}", headers=data["owner_headers"]),
        client.post(
            "/v1/waitlist",
            json={
                "professional_id": seeded["professional_id"],
                "customer_id": seeded["customer_id"],
                "start_at": slot_utc.isoformat(),
            },
            headers=data["owner_headers"],
        ),
    )

    assert cancel_resp.status_code == 200
    assert join_resp.status_code in (201, 422)

    async with db_module.engine.connect() as conn:
        entries_q = await conn.execute(
            text(
                """
                SELECT status FROM waitlist_entries
                WHERE org_id = :org_id AND professional_id = :prof_id AND start_at = :start_at
                """
            ),
            {
                "org_id": data["org"]["id"],
                "prof_id": seeded["professional_id"],
                "start_at": slot_naive,
            },
        )
        statuses = [row["status"] for row in entries_q.mappings().all()]

    if join_resp.status_code == 201:
        assert statuses == ["OFFERED"]
    else:
        assert statuses == []


@pytest.mark.asyncio
async def test_open_waitlist_offer_sets_viewed_at_once_and_preserves_on_reopen(client):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    staff = await api_create_staff(client, data["owner_headers"], data["org"]["id"])
    staff_headers = await api_login_headers(client, staff["email"], staff["password"])
    seeded = await _seed_waitlist_fixtures(data["org"]["id"])

    await _occupy_slot_with_other_customer(
        org_id=data["org"]["id"],
        professional_id=seeded["professional_id"],
        procedure_id=seeded["procedure_id"],
        start_at_naive=datetime(2026, 12, 27, 10, 0, 0),
    )

    create_resp = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded["professional_id"],
            "customer_id": seeded["customer_id"],
            "start_at": "2026-12-27T10:00:00Z",
        },
        headers=staff_headers,
    )
    entry_id = create_resp.json()["id"]

    # Transition entry to OFFERED with viewed_at IS NULL
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                UPDATE waitlist_entries
                SET status = 'OFFERED', expires_at = '2026-12-27 10:15:00', viewed_at = NULL
                WHERE id = :id
                """
            ),
            {"id": entry_id},
        )

    # First open at t0 sets viewed_at
    t0 = datetime(2026, 12, 27, 10, 1, 0)
    t1 = datetime(2026, 12, 27, 10, 5, 0)

    with patch.object(waitlist_service, "datetime") as mock_dt:
        mock_dt.now.return_value = t0.replace(tzinfo=UTC)
        first_open = await client.post(
            f"/v1/waitlist/{entry_id}/open",
            headers=staff_headers,
        )
    assert first_open.status_code == 200
    first_viewed_at = first_open.json()["viewed_at"]
    assert first_viewed_at == t0.isoformat()

    # Second open at t1 (4 minutes later, zero sleep) preserves t0
    with patch.object(waitlist_service, "datetime") as mock_dt:
        mock_dt.now.return_value = t1.replace(tzinfo=UTC)
        second_open = await client.post(
            f"/v1/waitlist/{entry_id}/open",
            headers=staff_headers,
        )
    assert second_open.status_code == 200
    assert second_open.json()["viewed_at"] == first_viewed_at


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "non_offered_status", ["IN_QUEUE", "CONFIRMED", "CANCELLED", "CLOSED"]
)
async def test_open_waitlist_offer_non_offered_status_returns_409(
    client, non_offered_status
):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded = await _seed_waitlist_fixtures(data["org"]["id"])

    await _occupy_slot_with_other_customer(
        org_id=data["org"]["id"],
        professional_id=seeded["professional_id"],
        procedure_id=seeded["procedure_id"],
        start_at_naive=datetime(2026, 12, 27, 11, 0, 0),
    )

    create_resp = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded["professional_id"],
            "customer_id": seeded["customer_id"],
            "start_at": "2026-12-27T11:00:00Z",
        },
        headers=data["owner_headers"],
    )
    entry_id = create_resp.json()["id"]

    if non_offered_status != "IN_QUEUE":
        async with db_module.engine.begin() as conn:
            await conn.execute(
                text("UPDATE waitlist_entries SET status = :status WHERE id = :id"),
                {"status": non_offered_status, "id": entry_id},
            )

    open_resp = await client.post(
        f"/v1/waitlist/{entry_id}/open",
        headers=data["owner_headers"],
    )
    assert open_resp.status_code == 409


@pytest.mark.asyncio
async def test_open_waitlist_offer_wrong_org_returns_404_and_root_returns_403(client):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    org_a = await setup_org_with_owner(client, root_headers)
    org_b = await setup_org_with_owner(client, root_headers)

    seeded_b = await _seed_waitlist_fixtures(org_b["org"]["id"])
    await _occupy_slot_with_other_customer(
        org_id=org_b["org"]["id"],
        professional_id=seeded_b["professional_id"],
        procedure_id=seeded_b["procedure_id"],
        start_at_naive=datetime(2026, 12, 27, 12, 0, 0),
    )

    create_b = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded_b["professional_id"],
            "customer_id": seeded_b["customer_id"],
            "start_at": "2026-12-27T12:00:00Z",
        },
        headers=org_b["owner_headers"],
    )
    entry_b_id = create_b.json()["id"]

    # Wrong org -> 404
    wrong_org_resp = await client.post(
        f"/v1/waitlist/{entry_b_id}/open",
        headers=org_a["owner_headers"],
    )
    assert wrong_org_resp.status_code == 404

    # ROOT -> 403
    root_resp = await client.post(
        f"/v1/waitlist/{entry_b_id}/open",
        headers=root_headers,
    )
    assert root_resp.status_code == 403


@pytest.mark.asyncio
async def test_open_waitlist_offer_expired_returns_409_and_does_not_set_viewed_at(
    client,
):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded = await _seed_waitlist_fixtures(data["org"]["id"])

    await _occupy_slot_with_other_customer(
        org_id=data["org"]["id"],
        professional_id=seeded["professional_id"],
        procedure_id=seeded["procedure_id"],
        start_at_naive=datetime(2026, 12, 27, 13, 0, 0),
    )

    create_resp = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded["professional_id"],
            "customer_id": seeded["customer_id"],
            "start_at": "2026-12-27T13:00:00Z",
        },
        headers=data["owner_headers"],
    )
    entry_id = create_resp.json()["id"]

    # Set OFFERED with expires_at in the past
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                UPDATE waitlist_entries
                SET status = 'OFFERED', expires_at = '2020-01-01 00:00:00', viewed_at = NULL
                WHERE id = :id
                """
            ),
            {"id": entry_id},
        )

    open_resp = await client.post(
        f"/v1/waitlist/{entry_id}/open",
        headers=data["owner_headers"],
    )
    assert open_resp.status_code == 409

    async with db_module.engine.connect() as conn:
        viewed_q = await conn.execute(
            text("SELECT viewed_at FROM waitlist_entries WHERE id = :id"),
            {"id": entry_id},
        )
        assert viewed_q.scalar() is None


@pytest.mark.asyncio
async def test_decline_waitlist_offer_below_limit_returns_to_queue_with_cooldown(
    client,
):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    staff = await api_create_staff(client, data["owner_headers"], data["org"]["id"])
    staff_headers = await api_login_headers(client, staff["email"], staff["password"])
    seeded = await _seed_waitlist_fixtures(data["org"]["id"])

    slot_naive = datetime(2026, 12, 28, 10, 0, 0)
    await _occupy_slot_with_other_customer(
        org_id=data["org"]["id"],
        professional_id=seeded["professional_id"],
        procedure_id=seeded["procedure_id"],
        start_at_naive=slot_naive,
    )

    create_resp = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded["professional_id"],
            "customer_id": seeded["customer_id"],
            "start_at": "2026-12-28T10:00:00Z",
        },
        headers=staff_headers,
    )
    entry_id = create_resp.json()["id"]

    # Put entry into OFFERED state with attempts=0 (max_attempts default is 3)
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                UPDATE waitlist_entries
                SET status = 'OFFERED', expires_at = '2099-01-01 00:00:00', attempts = 0
                WHERE id = :id
                """
            ),
            {"id": entry_id},
        )

    decline_resp = await client.post(
        f"/v1/waitlist/{entry_id}/decline",
        headers=staff_headers,
    )
    assert decline_resp.status_code == 200
    body = decline_resp.json()
    assert body["status"] == "IN_QUEUE"
    assert body["attempts"] == 1
    assert body["unseen_expirations"] == 0
    assert body["next_offer_at"] is not None
    assert body["expires_at"] is None
    assert body["viewed_at"] is None


@pytest.mark.asyncio
async def test_decline_waitlist_offer_at_limit_cancels_and_offers_next_eligible(client):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded_1 = await _seed_waitlist_fixtures(data["org"]["id"])
    seeded_2 = await _seed_waitlist_fixtures(data["org"]["id"])

    slot_naive = datetime(2026, 12, 28, 11, 0, 0)
    appt_id = await _occupy_slot_with_other_customer(
        org_id=data["org"]["id"],
        professional_id=seeded_1["professional_id"],
        procedure_id=seeded_1["procedure_id"],
        start_at_naive=slot_naive,
    )

    resp_1 = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded_1["professional_id"],
            "customer_id": seeded_1["customer_id"],
            "start_at": "2026-12-28T11:00:00Z",
        },
        headers=data["owner_headers"],
    )
    resp_2 = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded_1["professional_id"],
            "customer_id": seeded_2["customer_id"],
            "start_at": "2026-12-28T11:00:00Z",
        },
        headers=data["owner_headers"],
    )
    entry_1_id = resp_1.json()["id"]
    entry_2_id = resp_2.json()["id"]

    # Free the appointment so the slot is available for the waitlist offer chain,
    # and set entry_1 at attempts = 2 (limit is 3)
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text("UPDATE appointments SET status = 'CANCELLED' WHERE id = :id"),
            {"id": appt_id},
        )
        await conn.execute(
            text(
                """
                UPDATE waitlist_entries
                SET status = 'OFFERED', expires_at = '2099-01-01 00:00:00', attempts = 2
                WHERE id = :id
                """
            ),
            {"id": entry_1_id},
        )

    decline_resp = await client.post(
        f"/v1/waitlist/{entry_1_id}/decline",
        headers=data["owner_headers"],
    )
    assert decline_resp.status_code == 200
    body = decline_resp.json()
    assert body["status"] == "CANCELLED"
    assert body["attempts"] == 3
    assert body["exit_reason"] == "MAX_ATTEMPTS_REACHED"

    # Next eligible entry in queue must immediately receive the offer
    async with db_module.engine.connect() as conn:
        next_q = await conn.execute(
            text("SELECT status, expires_at FROM waitlist_entries WHERE id = :id"),
            {"id": entry_2_id},
        )
        next_row = next_q.mappings().one()

        audit_q = await conn.execute(
            text(
                """
                SELECT action FROM audit_logs
                WHERE entity_type = 'WAITLIST_ENTRY' AND entity_id = :id
                """
            ),
            {"id": entry_1_id},
        )
        actions = [r["action"] for r in audit_q.mappings().all()]

    assert next_row["status"] == "OFFERED"
    assert next_row["expires_at"] is not None
    assert "DECLINE" in actions


@pytest.mark.asyncio
async def test_decline_waitlist_offer_below_limit_also_offers_next_eligible_while_first_in_cooldown(
    client,
):
    """
    When entry_1 declines below max_attempts, entry_1 returns to IN_QUEUE with cooldown,
    so entry_2 (eligible now) immediately receives the offer.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded_1 = await _seed_waitlist_fixtures(data["org"]["id"])
    seeded_2 = await _seed_waitlist_fixtures(data["org"]["id"])

    slot_naive = datetime(2026, 12, 28, 12, 0, 0)
    appt_id = await _occupy_slot_with_other_customer(
        org_id=data["org"]["id"],
        professional_id=seeded_1["professional_id"],
        procedure_id=seeded_1["procedure_id"],
        start_at_naive=slot_naive,
    )

    resp_1 = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded_1["professional_id"],
            "customer_id": seeded_1["customer_id"],
            "start_at": "2026-12-28T12:00:00Z",
        },
        headers=data["owner_headers"],
    )
    resp_2 = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded_1["professional_id"],
            "customer_id": seeded_2["customer_id"],
            "start_at": "2026-12-28T12:00:00Z",
        },
        headers=data["owner_headers"],
    )
    entry_1_id = resp_1.json()["id"]
    entry_2_id = resp_2.json()["id"]

    async with db_module.engine.begin() as conn:
        await conn.execute(
            text("UPDATE appointments SET status = 'CANCELLED' WHERE id = :id"),
            {"id": appt_id},
        )
        await conn.execute(
            text(
                """
                UPDATE waitlist_entries
                SET status = 'OFFERED', expires_at = '2099-01-01 00:00:00', attempts = 0
                WHERE id = :id
                """
            ),
            {"id": entry_1_id},
        )

    decline_resp = await client.post(
        f"/v1/waitlist/{entry_1_id}/decline",
        headers=data["owner_headers"],
    )
    assert decline_resp.status_code == 200
    assert decline_resp.json()["status"] == "IN_QUEUE"

    async with db_module.engine.connect() as conn:
        next_status_q = await conn.execute(
            text("SELECT status FROM waitlist_entries WHERE id = :id"),
            {"id": entry_2_id},
        )
        assert next_status_q.scalar() == "OFFERED"


@pytest.mark.asyncio
async def test_decline_waitlist_offer_not_offered_or_expired_returns_409(client):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded = await _seed_waitlist_fixtures(data["org"]["id"])

    await _occupy_slot_with_other_customer(
        org_id=data["org"]["id"],
        professional_id=seeded["professional_id"],
        procedure_id=seeded["procedure_id"],
        start_at_naive=datetime(2026, 12, 28, 13, 0, 0),
    )

    create_resp = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded["professional_id"],
            "customer_id": seeded["customer_id"],
            "start_at": "2026-12-28T13:00:00Z",
        },
        headers=data["owner_headers"],
    )
    entry_id = create_resp.json()["id"]

    # IN_QUEUE -> 409
    in_queue_resp = await client.post(
        f"/v1/waitlist/{entry_id}/decline",
        headers=data["owner_headers"],
    )
    assert in_queue_resp.status_code == 409

    # Expired OFFERED -> 409
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                UPDATE waitlist_entries
                SET status = 'OFFERED', expires_at = '2020-01-01 00:00:00'
                WHERE id = :id
                """
            ),
            {"id": entry_id},
        )

    expired_resp = await client.post(
        f"/v1/waitlist/{entry_id}/decline",
        headers=data["owner_headers"],
    )
    assert expired_resp.status_code == 409


@pytest.mark.asyncio
async def test_decline_waitlist_offer_wrong_org_returns_404_and_root_returns_403(
    client,
):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    org_a = await setup_org_with_owner(client, root_headers)
    org_b = await setup_org_with_owner(client, root_headers)

    seeded_b = await _seed_waitlist_fixtures(org_b["org"]["id"])
    await _occupy_slot_with_other_customer(
        org_id=org_b["org"]["id"],
        professional_id=seeded_b["professional_id"],
        procedure_id=seeded_b["procedure_id"],
        start_at_naive=datetime(2026, 12, 28, 14, 0, 0),
    )

    create_b = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded_b["professional_id"],
            "customer_id": seeded_b["customer_id"],
            "start_at": "2026-12-28T14:00:00Z",
        },
        headers=org_b["owner_headers"],
    )
    entry_b_id = create_b.json()["id"]

    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                UPDATE waitlist_entries
                SET status = 'OFFERED', expires_at = '2099-01-01 00:00:00'
                WHERE id = :id
                """
            ),
            {"id": entry_b_id},
        )

    # Wrong org -> 404
    wrong_org_resp = await client.post(
        f"/v1/waitlist/{entry_b_id}/decline",
        headers=org_a["owner_headers"],
    )
    assert wrong_org_resp.status_code == 404

    # ROOT -> 403
    root_resp = await client.post(
        f"/v1/waitlist/{entry_b_id}/decline",
        headers=root_headers,
    )
    assert root_resp.status_code == 403


@pytest.mark.asyncio
async def test_confirm_waitlist_offer_creates_appointment_and_closes_other_entries(
    client,
):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    staff = await api_create_staff(client, data["owner_headers"], data["org"]["id"])
    staff_headers = await api_login_headers(client, staff["email"], staff["password"])

    seeded_1 = await _seed_waitlist_fixtures(data["org"]["id"])
    seeded_2 = await _seed_waitlist_fixtures(data["org"]["id"])

    slot_naive = datetime(2026, 12, 29, 10, 0, 0)
    appt_id = await _occupy_slot_with_other_customer(
        org_id=data["org"]["id"],
        professional_id=seeded_1["professional_id"],
        procedure_id=seeded_1["procedure_id"],
        start_at_naive=slot_naive,
    )

    resp_1 = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded_1["professional_id"],
            "customer_id": seeded_1["customer_id"],
            "start_at": "2026-12-29T10:00:00Z",
        },
        headers=staff_headers,
    )
    resp_2 = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded_1["professional_id"],
            "customer_id": seeded_2["customer_id"],
            "start_at": "2026-12-29T10:00:00Z",
        },
        headers=staff_headers,
    )
    entry_1_id = resp_1.json()["id"]
    entry_2_id = resp_2.json()["id"]

    # Free the slot and set entry_1 as OFFERED
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text("UPDATE appointments SET status = 'CANCELLED' WHERE id = :id"),
            {"id": appt_id},
        )
        await conn.execute(
            text(
                """
                UPDATE waitlist_entries
                SET status = 'OFFERED', expires_at = '2099-01-01 00:00:00'
                WHERE id = :id
                """
            ),
            {"id": entry_1_id},
        )

    confirm_resp = await client.post(
        f"/v1/waitlist/{entry_1_id}/confirm",
        json={
            "procedure_id": seeded_1["procedure_id"],
            "notes": "Confirmed via waitlist",
        },
        headers=staff_headers,
    )
    assert confirm_resp.status_code == 201, confirm_resp.text
    body = confirm_resp.json()
    assert body["entry"]["status"] == "CONFIRMED"
    assert body["entry"]["exit_reason"] == "CONFIRMED"
    assert body["entry"]["expires_at"] is None
    assert body["appointment"]["status"] == "SCHEDULED"
    assert body["appointment"]["customer_id"] == seeded_1["customer_id"]

    # Verify entry_2 was closed with SLOT_BOOKED and audit logs exist
    async with db_module.engine.connect() as conn:
        e2_q = await conn.execute(
            text("SELECT status, exit_reason FROM waitlist_entries WHERE id = :id"),
            {"id": entry_2_id},
        )
        e2_row = e2_q.mappings().one()

        audit_q = await conn.execute(
            text(
                """
                SELECT action FROM audit_logs
                WHERE entity_type = 'WAITLIST_ENTRY' AND entity_id = :id AND action = 'CONFIRM'
                """
            ),
            {"id": entry_1_id},
        )
        assert audit_q.first() is not None

    assert e2_row["status"] == "CLOSED"
    assert e2_row["exit_reason"] == "SLOT_BOOKED"


@pytest.mark.asyncio
async def test_confirm_waitlist_offer_idempotent_retry_returns_200_and_422_if_appointment_cancelled(
    client,
):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded = await _seed_waitlist_fixtures(data["org"]["id"])

    slot_naive = datetime(2026, 12, 29, 11, 0, 0)
    appt_id = await _occupy_slot_with_other_customer(
        org_id=data["org"]["id"],
        professional_id=seeded["professional_id"],
        procedure_id=seeded["procedure_id"],
        start_at_naive=slot_naive,
    )

    resp = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded["professional_id"],
            "customer_id": seeded["customer_id"],
            "start_at": "2026-12-29T11:00:00Z",
        },
        headers=data["owner_headers"],
    )
    entry_id = resp.json()["id"]

    async with db_module.engine.begin() as conn:
        await conn.execute(
            text("UPDATE appointments SET status = 'CANCELLED' WHERE id = :id"),
            {"id": appt_id},
        )
        await conn.execute(
            text(
                """
                UPDATE waitlist_entries
                SET status = 'OFFERED', expires_at = '2099-01-01 00:00:00'
                WHERE id = :id
                """
            ),
            {"id": entry_id},
        )

    payload = {"procedure_id": seeded["procedure_id"]}
    first_confirm = await client.post(
        f"/v1/waitlist/{entry_id}/confirm",
        json=payload,
        headers=data["owner_headers"],
    )
    assert first_confirm.status_code == 201
    created_appt_id = first_confirm.json()["appointment"]["id"]

    # Second confirm with active appointment returns 200 without creating duplicate
    second_confirm = await client.post(
        f"/v1/waitlist/{entry_id}/confirm",
        json=payload,
        headers=data["owner_headers"],
    )
    assert second_confirm.status_code == 200
    assert second_confirm.json()["appointment"]["id"] == created_appt_id

    # Cancel the appointment -> retry confirm must now fail with 422
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text("UPDATE appointments SET status = 'CANCELLED' WHERE id = :id"),
            {"id": created_appt_id},
        )

    third_confirm = await client.post(
        f"/v1/waitlist/{entry_id}/confirm",
        json=payload,
        headers=data["owner_headers"],
    )
    assert third_confirm.status_code == 422


@pytest.mark.asyncio
async def test_confirm_waitlist_offer_expired_booked_or_cancelled_slot_errors(client):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded = await _seed_waitlist_fixtures(data["org"]["id"])

    slot_naive = datetime(2026, 12, 29, 12, 0, 0)
    appt_id = await _occupy_slot_with_other_customer(
        org_id=data["org"]["id"],
        professional_id=seeded["professional_id"],
        procedure_id=seeded["procedure_id"],
        start_at_naive=slot_naive,
    )

    resp = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded["professional_id"],
            "customer_id": seeded["customer_id"],
            "start_at": "2026-12-29T12:00:00Z",
        },
        headers=data["owner_headers"],
    )
    entry_id = resp.json()["id"]
    payload = {"procedure_id": seeded["procedure_id"]}

    # Expired offer -> 422
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                UPDATE waitlist_entries
                SET status = 'OFFERED', expires_at = '2020-01-01 00:00:00'
                WHERE id = :id
                """
            ),
            {"id": entry_id},
        )
    exp_resp = await client.post(
        f"/v1/waitlist/{entry_id}/confirm", json=payload, headers=data["owner_headers"]
    )
    assert exp_resp.status_code == 422

    # Valid offer, but slot already booked by another appointment -> 409
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                UPDATE waitlist_entries
                SET status = 'OFFERED', expires_at = '2099-01-01 00:00:00'
                WHERE id = :id
                """
            ),
            {"id": entry_id},
        )
    booked_resp = await client.post(
        f"/v1/waitlist/{entry_id}/confirm", json=payload, headers=data["owner_headers"]
    )
    assert booked_resp.status_code == 409

    # Free appointment, add blackout -> 422 "Appointment cancelled"
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text("UPDATE appointments SET status = 'CANCELLED' WHERE id = :id"),
            {"id": appt_id},
        )
        await conn.execute(
            text(
                """
                INSERT INTO blackouts (professional_id, start_at, end_at, reason, status)
                VALUES (:prof_id, '2026-12-29 08:00:00', '2026-12-29 18:00:00', 'Cancelled', 'ACCEPTED')
                """
            ),
            {"prof_id": seeded["professional_id"]},
        )
    cancelled_resp = await client.post(
        f"/v1/waitlist/{entry_id}/confirm", json=payload, headers=data["owner_headers"]
    )
    assert cancelled_resp.status_code == 422
    assert cancelled_resp.json()["detail"] == "Appointment cancelled."

    # Confirm no appointment was created for the waitlist customer and entry remains OFFERED
    async with db_module.engine.connect() as conn:
        appt_count_q = await conn.execute(
            text(
                """
                SELECT COUNT(*) FROM appointments
                WHERE organization_id = :org_id
                  AND customer_id = :cust_id
                  AND start_at = :start_at
                """
            ),
            {
                "org_id": data["org"]["id"],
                "cust_id": seeded["customer_id"],
                "start_at": slot_naive,
            },
        )
        assert appt_count_q.scalar() == 0

        entry_status_q = await conn.execute(
            text("SELECT status, exit_reason FROM waitlist_entries WHERE id = :id"),
            {"id": entry_id},
        )
        entry_row = entry_status_q.mappings().one()
        assert entry_row["status"] == "OFFERED"
        assert entry_row["exit_reason"] is None


@pytest.mark.asyncio
async def test_concurrent_confirm_and_expiration_only_one_wins_consistently(client):
    """
    Race condition between offer confirmation and expiration at the exact boundary.
    Exactly one operation must transition the row, leaving the database in a consistent state:
    - Either Confirmation wins -> entry=CONFIRMED, 1 SCHEDULED appointment created;
    - Or Expiration wins -> entry=IN_QUEUE/CANCELLED, 0 appointments created.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded = await _seed_waitlist_fixtures(data["org"]["id"])

    slot_naive = datetime(2026, 12, 29, 14, 0, 0)
    appt_id = await _occupy_slot_with_other_customer(
        org_id=data["org"]["id"],
        professional_id=seeded["professional_id"],
        procedure_id=seeded["procedure_id"],
        start_at_naive=slot_naive,
    )

    resp = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded["professional_id"],
            "customer_id": seeded["customer_id"],
            "start_at": "2026-12-29T14:00:00Z",
        },
        headers=data["owner_headers"],
    )
    entry_id = resp.json()["id"]

    boundary_now = datetime(2026, 12, 29, 13, 30, 0)

    # Free the slot and set OFFERED expiring right at boundary_now
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text("UPDATE appointments SET status = 'CANCELLED' WHERE id = :id"),
            {"id": appt_id},
        )
        await conn.execute(
            text(
                """
                UPDATE waitlist_entries
                SET status = 'OFFERED', expires_at = :exp, viewed_at = NULL, attempts = 0, unseen_expirations = 0
                WHERE id = :id
                """
            ),
            {"exp": boundary_now, "id": entry_id},
        )

    async def _run_expiration_step():
        async with db_module.engine.begin() as conn:
            await lock_professionals(conn, [seeded["professional_id"]])
            res = await conn.execute(
                text(
                    """
                    UPDATE waitlist_entries
                    SET status = 'IN_QUEUE',
                        unseen_expirations = 1,
                        expires_at = NULL,
                        joined_at = :now,
                        next_offer_at = :next_offer
                    WHERE id = :id
                      AND status = 'OFFERED'
                      AND expires_at <= :now
                    """
                ),
                {
                    "id": entry_id,
                    "now": boundary_now,
                    "next_offer": boundary_now + timedelta(minutes=2),
                },
            )
            return res.rowcount

    # Confirmation runs 1 second before boundary_now (still valid) while expiration runs at boundary_now
    confirm_task = waitlist_service.confirm_waitlist_offer(
        entry_id=entry_id,
        org_id=data["org"]["id"],
        procedure_id=seeded["procedure_id"],
        duration_minutes=30,
        now=boundary_now - timedelta(seconds=1),
    )
    expire_task = _run_expiration_step()

    results = await asyncio.gather(confirm_task, expire_task, return_exceptions=True)
    confirm_res, expire_rowcount = results

    async with db_module.engine.connect() as conn:
        entry_q = await conn.execute(
            text("SELECT status FROM waitlist_entries WHERE id = :id"),
            {"id": entry_id},
        )
        final_status = entry_q.scalar()

        appt_q = await conn.execute(
            text(
                """
                SELECT COUNT(*) FROM appointments
                WHERE organization_id = :org_id
                  AND customer_id = :cust_id
                  AND start_at = :start_at
                  AND status = 'SCHEDULED'
                """
            ),
            {
                "org_id": data["org"]["id"],
                "cust_id": seeded["customer_id"],
                "start_at": slot_naive,
            },
        )
        appt_count = appt_q.scalar()

    if isinstance(confirm_res, dict):
        # Confirmation won: expiration affected 0 rows, entry is CONFIRMED, 1 appointment exists
        assert expire_rowcount == 0
        assert final_status == "CONFIRMED"
        assert appt_count == 1
    else:
        # Expiration won: confirmation failed with WaitlistRuleError, entry is IN_QUEUE, 0 appointments exist
        assert expire_rowcount == 1
        assert final_status == "IN_QUEUE"
        assert appt_count == 0


@pytest.mark.asyncio
async def test_concurrent_decline_and_expiration_only_one_wins_consistently(client):
    """
    Racing `decline_waitlist_offer` against conditional expiration at the exact deadline
    (`expires_at == now`) must let only one win:
    - Exactly one operation mutates the entry (`attempts` ends at 1, never 2).
    - With `waitlist_max_attempts = 1`, the entry transitions to `CANCELLED` with
      `exit_reason = 'MAX_ATTEMPTS_REACHED'`.
    - If expiration wins first, `decline_waitlist_offer` raises `WaitlistRuleError`
      (`ENTRY_NOT_OFFERED`) without altering the row.
    """
    from app.api.v1.services.professional_locks import lock_professionals

    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    org_id = data["org"]["id"]

    # Set max_attempts = 1 so a single viewed decline/expiration closes the entry cleanly
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                UPDATE organization_settings
                SET waitlist_max_attempts = 1
                WHERE organization_id = :org_id
                """
            ),
            {"org_id": org_id},
        )

    seeded = await _seed_waitlist_fixtures(org_id)
    now = datetime(2015, 8, 20, 10, 0, 0)
    slot_naive = datetime(2027, 4, 10, 14, 0, 0)

    # Seed an OFFERED entry whose expires_at equals `now` (exact boundary)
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
                    :joined, :expires_at, :viewed_at, 0, 0
                )
                """
            ),
            {
                "org_id": org_id,
                "prof_id": seeded["professional_id"],
                "slot": slot_naive,
                "cust_id": seeded["customer_id"],
                "joined": now - timedelta(hours=1),
                "expires_at": now,
                "viewed_at": now - timedelta(minutes=2),
            },
        )
        entry_id = int(
            (
                await conn.execute(
                    text(
                        "SELECT id FROM waitlist_entries WHERE org_id = :org_id ORDER BY id DESC LIMIT 1"
                    ),
                    {"org_id": org_id},
                )
            ).scalar()
        )

    async def attempt_decline():
        return await waitlist_service.decline_waitlist_offer(
            entry_id=entry_id,
            org_id=org_id,
            now=now,
        )

    async def attempt_expiration() -> int:
        async with db_module.engine.begin() as conn:
            await lock_professionals(conn, [seeded["professional_id"]])
            res = await conn.execute(
                text(
                    """
                    UPDATE waitlist_entries
                    SET status = 'CANCELLED',
                        attempts = attempts + 1,
                        exit_reason = 'MAX_ATTEMPTS_REACHED',
                        expires_at = NULL
                    WHERE id = :id
                      AND status = 'OFFERED'
                      AND expires_at <= :now
                    """
                ),
                {"id": entry_id, "now": now},
            )
            return int(res.rowcount or 0)

    decline_outcome, expiration_rowcount = await asyncio.gather(
        attempt_decline(),
        attempt_expiration(),
        return_exceptions=True,
    )

    assert not isinstance(expiration_rowcount, Exception), (
        f"Unexpected expiration error: {expiration_rowcount}"
    )

    if isinstance(decline_outcome, waitlist_service.WaitlistRuleError):
        # Expiration won first; decline must be rejected with ENTRY_NOT_OFFERED
        assert decline_outcome.code == "ENTRY_NOT_OFFERED"
        assert expiration_rowcount == 1
    else:
        # Decline won first; expiration conditional UPDATE must affect 0 rows
        assert not isinstance(decline_outcome, Exception), (
            f"Unexpected decline error: {decline_outcome}"
        )
        assert expiration_rowcount == 0

    # Verify final DB state: attempts == 1 (never 2), status == CANCELLED, exit_reason == MAX_ATTEMPTS_REACHED
    async with db_module.engine.connect() as conn:
        final_row = (
            (
                await conn.execute(
                    text(
                        """
                    SELECT status, attempts, exit_reason
                    FROM waitlist_entries
                    WHERE id = :id
                    """
                    ),
                    {"id": entry_id},
                )
            )
            .mappings()
            .one()
        )

    assert final_row["status"] == "CANCELLED"
    assert int(final_row["attempts"]) == 1
    assert final_row["exit_reason"] == "MAX_ATTEMPTS_REACHED"


@pytest.mark.asyncio
async def test_expire_overdue_offers_handles_viewed_unviewed_active_and_idempotency(
    client,
):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)

    seeded_viewed = await _seed_waitlist_fixtures(data["org"]["id"])
    seeded_unviewed = await _seed_waitlist_fixtures(data["org"]["id"])
    seeded_active = await _seed_waitlist_fixtures(data["org"]["id"])

    now = datetime(2014, 4, 15, 10, 0, 0)
    slot_1 = datetime(2026, 12, 30, 14, 0, 0)
    slot_2 = datetime(2026, 12, 30, 15, 0, 0)
    slot_3 = datetime(2026, 12, 30, 16, 0, 0)

    # Seed 3 OFFERED entries directly:
    # 1) Viewed and expired (expires_at == now) -> attempts=1, IN_QUEUE with cooldown
    # 2) Unviewed and expired (expires_at < now) -> unseen_expirations=1, IN_QUEUE with cooldown
    # 3) Still active (expires_at > now) -> untouched (remains OFFERED)
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO waitlist_entries (
                    org_id, professional_id, start_at, customer_id, status,
                    joined_at, expires_at, viewed_at, attempts, unseen_expirations
                )
                VALUES
                    (:org_id, :prof_1, :slot_1, :cust_1, 'OFFERED', :joined, :now, :viewed, 0, 0),
                    (:org_id, :prof_2, :slot_2, :cust_2, 'OFFERED', :joined, :past, NULL, 0, 0),
                    (:org_id, :prof_3, :slot_3, :cust_3, 'OFFERED', :joined, :future, NULL, 0, 0)
                """
            ),
            {
                "org_id": data["org"]["id"],
                "prof_1": seeded_viewed["professional_id"],
                "cust_1": seeded_viewed["customer_id"],
                "slot_1": slot_1,
                "prof_2": seeded_unviewed["professional_id"],
                "cust_2": seeded_unviewed["customer_id"],
                "slot_2": slot_2,
                "prof_3": seeded_active["professional_id"],
                "cust_3": seeded_active["customer_id"],
                "slot_3": slot_3,
                "joined": now - timedelta(hours=1),
                "now": now,
                "viewed": now - timedelta(minutes=5),
                "past": now - timedelta(minutes=2),
                "future": now + timedelta(minutes=5),
            },
        )

    # First run processes the 2 expired entries and leaves the active one untouched
    first_summary = await waitlist_service.expire_overdue_offers(
        now=now,
        db_engine=db_module.engine,
    )
    assert first_summary == {"processed": 2, "offers_sent": 0, "errors": 0}

    # Second run immediately after must be a no-op (Idempotency)
    second_summary = await waitlist_service.expire_overdue_offers(
        now=now,
        db_engine=db_module.engine,
    )
    assert second_summary == {"processed": 0, "offers_sent": 0, "errors": 0}

    async with db_module.engine.connect() as conn:
        rows_q = await conn.execute(
            text(
                """
                SELECT customer_id, status, attempts, unseen_expirations, expires_at, next_offer_at
                FROM waitlist_entries
                WHERE org_id = :org_id
                ORDER BY id ASC
                """
            ),
            {"org_id": data["org"]["id"]},
        )
        rows = {r["customer_id"]: dict(r) for r in rows_q.mappings().all()}

        audit_q = await conn.execute(
            text(
                """
                SELECT COUNT(*) FROM audit_logs
                WHERE organization_id = :org_id
                  AND action = 'EXPIRE'
                  AND actor_user_id IS NULL
                  AND ip_address IS NULL
                """
            ),
            {"org_id": data["org"]["id"]},
        )
        expire_audit_count = audit_q.scalar()

    r1 = rows[seeded_viewed["customer_id"]]
    assert r1["status"] == "IN_QUEUE"
    assert r1["attempts"] == 1
    assert r1["unseen_expirations"] == 0
    assert r1["expires_at"] is None
    assert r1["next_offer_at"] is not None

    r2 = rows[seeded_unviewed["customer_id"]]
    assert r2["status"] == "IN_QUEUE"
    assert r2["attempts"] == 0
    assert r2["unseen_expirations"] == 1
    assert r2["expires_at"] is None
    assert r2["next_offer_at"] is not None

    r3 = rows[seeded_active["customer_id"]]
    assert r3["status"] == "OFFERED"
    assert r3["attempts"] == 0
    assert r3["unseen_expirations"] == 0

    assert expire_audit_count == 2


@pytest.mark.asyncio
async def test_expire_overdue_offers_chains_offer_to_next_eligible_customer(client):
    """When an offer expires, the next eligible IN_QUEUE customer immediately gets OFFERED."""
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)

    seeded_1 = await _seed_waitlist_fixtures(data["org"]["id"])
    seeded_2 = await _seed_waitlist_fixtures(data["org"]["id"])

    now = datetime(2026, 12, 30, 11, 0, 0)
    slot = datetime(2026, 12, 30, 17, 0, 0)

    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                "DELETE FROM waitlist_entries WHERE status = 'OFFERED' AND expires_at <= :now"
            ),
            {"now": now},
        )
        await conn.execute(
            text(
                """
                INSERT INTO waitlist_entries (
                    org_id, professional_id, start_at, customer_id, status,
                    joined_at, expires_at, viewed_at, attempts, unseen_expirations
                )
                VALUES
                    (:org_id, :prof_id, :slot, :cust_1, 'OFFERED', :joined_1, :past, NULL, 0, 0),
                    (:org_id, :prof_id, :slot, :cust_2, 'IN_QUEUE', :joined_2, NULL, NULL, 0, 0)
                """
            ),
            {
                "org_id": data["org"]["id"],
                "prof_id": seeded_1["professional_id"],
                "slot": slot,
                "cust_1": seeded_1["customer_id"],
                "joined_1": now - timedelta(hours=2),
                "past": now - timedelta(minutes=1),
                "cust_2": seeded_2["customer_id"],
                "joined_2": now - timedelta(hours=1),
            },
        )

    summary = await waitlist_service.expire_overdue_offers(
        now=now,
        db_engine=db_module.engine,
    )
    assert summary == {"processed": 1, "offers_sent": 1, "errors": 0}

    async with db_module.engine.connect() as conn:
        rows_q = await conn.execute(
            text(
                """
                SELECT customer_id, status, expires_at, unseen_expirations
                FROM waitlist_entries
                WHERE org_id = :org_id
                """
            ),
            {"org_id": data["org"]["id"]},
        )
        rows = {r["customer_id"]: dict(r) for r in rows_q.mappings().all()}

    assert rows[seeded_1["customer_id"]]["status"] == "IN_QUEUE"
    assert rows[seeded_1["customer_id"]]["unseen_expirations"] == 1
    assert rows[seeded_2["customer_id"]]["status"] == "OFFERED"
    assert rows[seeded_2["customer_id"]]["expires_at"] is not None

    async with db_module.engine.connect() as conn:
        offer_audit_q = await conn.execute(
            text(
                """
                SELECT actor_user_id, action, entity_type, entity_id, metadata
                FROM audit_logs
                WHERE organization_id = :org_id
                  AND action = 'OFFER'
                  AND entity_type = 'WAITLIST_ENTRY'
                ORDER BY id DESC LIMIT 1
                """
            ),
            {"org_id": data["org"]["id"]},
        )
        offer_audit = offer_audit_q.mappings().one_or_none()

    assert offer_audit is not None
    assert offer_audit["actor_user_id"] is None
    offer_meta = (
        json.loads(offer_audit["metadata"])
        if isinstance(offer_audit["metadata"], str)
        else offer_audit["metadata"]
    )
    assert offer_meta["source"] == "system"
    assert offer_meta["trigger"] == "offer_expired"


@pytest.mark.asyncio
async def test_blackout_approval_cancels_overlapping_active_entries_and_confirm_returns_422(
    client,
):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    org_id = data["org"]["id"]

    # Create professional linked to owner so owner can request blackout
    prof_resp = await client.post(
        "/v1/professionals",
        json={
            "organization_id": org_id,
            "user_id": data["owner"]["id"],
            "name": unique_name("ProBlackout"),
            "buffer_time_minutes": 0,
            "is_active": True,
        },
        headers=data["owner_headers"],
    )
    assert prof_resp.status_code == 201
    prof_id = int(prof_resp.json()["message"].split("PfID = ")[1].split(",")[0])

    # Seed procedure and 6 customers
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO procedures (organization_id, name, duration_minutes, price, is_active)
                VALUES (:org_id, :name, 30, 100.00, TRUE)
                """
            ),
            {"org_id": org_id, "name": unique_name("Proc")},
        )
        proc_q = await conn.execute(
            text(
                "SELECT id FROM procedures WHERE organization_id = :org_id ORDER BY id DESC LIMIT 1"
            ),
            {"org_id": org_id},
        )
        procedure_id = proc_q.scalar()

        customer_ids = []
        for idx in range(6):
            await conn.execute(
                text(
                    """
                    INSERT INTO customers (organization_id, name, email, phone, is_active)
                    VALUES (:org_id, :name, :email, '11999990000', TRUE)
                    """
                ),
                {
                    "org_id": org_id,
                    "name": unique_name(f"Cust{idx}"),
                    "email": unique_email(),
                },
            )
            cq = await conn.execute(
                text(
                    "SELECT id FROM customers WHERE organization_id = :org_id ORDER BY id DESC LIMIT 1"
                ),
                {"org_id": org_id},
            )
            customer_ids.append(cq.scalar())

    base_day = (datetime.now(UTC) + timedelta(days=10)).replace(
        hour=0, minute=0, second=0, microsecond=0, tzinfo=None
    )
    slot_in_1 = base_day + timedelta(hours=9)  # inside [09:00, 12:00)
    slot_in_2 = base_day + timedelta(hours=10)  # inside [09:00, 12:00)
    slot_in_3 = base_day + timedelta(hours=11)  # inside [09:00, 12:00)
    slot_out = base_day + timedelta(
        hours=12
    )  # boundary end (outside half-open [start, end))

    # Seed entries in multiple states inside and outside window:
    # IN_QUEUE eligible inside window -> becomes CANCELLED / SCHEDULE_CANCELLED
    # IN_QUEUE in cooldown inside window -> becomes CANCELLED / SCHEDULE_CANCELLED
    # OFFERED inside window -> becomes CANCELLED / SCHEDULE_CANCELLED
    # CLOSED inside window -> stays CLOSED
    # CANCELLED (REMOVED_BY_ORGANIZATION) inside window -> keeps original exit_reason
    # IN_QUEUE outside window (12:00) -> stays IN_QUEUE
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO waitlist_entries (
                    org_id, professional_id, start_at, customer_id, status,
                    joined_at, expires_at, next_offer_at, exit_reason
                )
                VALUES
                    (:org_id, :prof_id, :s1, :c0, 'IN_QUEUE', :joined, NULL, NULL, NULL),
                    (:org_id, :prof_id, :s1, :c1, 'IN_QUEUE', :joined, NULL, :cooldown, NULL),
                    (:org_id, :prof_id, :s2, :c2, 'OFFERED', :joined, :expires, NULL, NULL),
                    (:org_id, :prof_id, :s3, :c3, 'CLOSED', :joined, NULL, NULL, 'SLOT_BOOKED'),
                    (:org_id, :prof_id, :s3, :c4, 'CANCELLED', :joined, NULL, NULL, 'REMOVED_BY_ORGANIZATION'),
                    (:org_id, :prof_id, :s_out, :c5, 'IN_QUEUE', :joined, NULL, NULL, NULL)
                """
            ),
            {
                "org_id": org_id,
                "prof_id": prof_id,
                "s1": slot_in_1,
                "s2": slot_in_2,
                "s3": slot_in_3,
                "s_out": slot_out,
                "c0": customer_ids[0],
                "c1": customer_ids[1],
                "c2": customer_ids[2],
                "c3": customer_ids[3],
                "c4": customer_ids[4],
                "c5": customer_ids[5],
                "joined": base_day - timedelta(days=1),
                "cooldown": base_day + timedelta(hours=8),
                "expires": base_day + timedelta(hours=11),
            },
        )
        entries_q = await conn.execute(
            text(
                "SELECT id, customer_id FROM waitlist_entries WHERE org_id = :org_id ORDER BY id ASC"
            ),
            {"org_id": org_id},
        )
        entry_by_cust = {r["customer_id"]: r["id"] for r in entries_q.mappings().all()}

    # Create blackout (status=PENDING) -> must NOT alter any waitlist entries
    create_bo_resp = await client.post(
        f"/v1/professionals/{prof_id}/blackouts",
        json={
            "start_at": slot_in_1.isoformat(),
            "end_at": slot_out.isoformat(),
            "reason": "Doctor unavailable",
        },
        headers=data["owner_headers"],
    )
    assert create_bo_resp.status_code == 201
    blackout_id = int(
        create_bo_resp.json()["message"].split("BlackoutID = ")[1].rstrip(".")
    )

    async with db_module.engine.connect() as conn:
        pending_check = await conn.execute(
            text("SELECT status FROM waitlist_entries WHERE id = :id"),
            {"id": entry_by_cust[customer_ids[0]]},
        )
        assert pending_check.scalar() == "IN_QUEUE"

    # Approve blackout -> cancels entries 0, 1, 2 with SCHEDULE_CANCELLED
    approve_resp = await client.post(
        f"/v1/blackouts/{blackout_id}/approve",
        headers=data["owner_headers"],
    )
    assert approve_resp.status_code == 200

    async with db_module.engine.connect() as conn:
        after_q = await conn.execute(
            text(
                "SELECT customer_id, status, exit_reason, expires_at, next_offer_at "
                "FROM waitlist_entries WHERE org_id = :org_id"
            ),
            {"org_id": org_id},
        )
        after_rows = {r["customer_id"]: dict(r) for r in after_q.mappings().all()}

        audit_q = await conn.execute(
            text(
                """
                SELECT COUNT(*) FROM audit_logs
                WHERE organization_id = :org_id
                  AND actor_user_id = :actor_id
                  AND action = 'CANCEL'
                  AND entity_type = 'WAITLIST_ENTRY'
                """
            ),
            {"org_id": org_id, "actor_id": data["owner"]["id"]},
        )
        cancel_audit_count = audit_q.scalar()

    for idx in (0, 1, 2):
        row = after_rows[customer_ids[idx]]
        assert row["status"] == "CANCELLED"
        assert row["exit_reason"] == "SCHEDULE_CANCELLED"
        assert row["expires_at"] is None
        assert row["next_offer_at"] is None

    assert after_rows[customer_ids[3]]["status"] == "CLOSED"
    assert after_rows[customer_ids[3]]["exit_reason"] == "SLOT_BOOKED"
    assert after_rows[customer_ids[4]]["status"] == "CANCELLED"
    assert after_rows[customer_ids[4]]["exit_reason"] == "REMOVED_BY_ORGANIZATION"
    assert after_rows[customer_ids[5]]["status"] == "IN_QUEUE"
    assert cancel_audit_count == 3

    # Confirming an entry cancelled by schedule returns 422 "Appointment cancelled."
    offered_cancelled_id = entry_by_cust[customer_ids[2]]
    confirm_cancelled_resp = await client.post(
        f"/v1/waitlist/{offered_cancelled_id}/confirm",
        json={"procedure_id": procedure_id},
        headers=data["owner_headers"],
    )
    assert confirm_cancelled_resp.status_code == 422
    assert confirm_cancelled_resp.json()["detail"] == "Appointment cancelled."


@pytest.mark.asyncio
async def test_blackout_rejection_does_not_alter_waitlist_entries(client):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    org_id = data["org"]["id"]

    prof_resp = await client.post(
        "/v1/professionals",
        json={
            "organization_id": org_id,
            "user_id": data["owner"]["id"],
            "name": unique_name("ProReject"),
            "buffer_time_minutes": 0,
            "is_active": True,
        },
        headers=data["owner_headers"],
    )
    prof_id = int(prof_resp.json()["message"].split("PfID = ")[1].split(",")[0])
    seeded = await _seed_waitlist_fixtures(org_id)

    slot_start = (datetime.now(UTC) + timedelta(days=12)).replace(
        hour=14, minute=0, second=0, microsecond=0, tzinfo=None
    )
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO waitlist_entries (
                    org_id, professional_id, start_at, customer_id, status, joined_at
                )
                VALUES (:org_id, :prof_id, :slot, :cust_id, 'IN_QUEUE', :joined)
                """
            ),
            {
                "org_id": org_id,
                "prof_id": prof_id,
                "slot": slot_start,
                "cust_id": seeded["customer_id"],
                "joined": slot_start - timedelta(hours=2),
            },
        )
        eq = await conn.execute(
            text(
                "SELECT id FROM waitlist_entries WHERE org_id = :org_id ORDER BY id DESC LIMIT 1"
            ),
            {"org_id": org_id},
        )
        entry_id = eq.scalar()

    create_bo = await client.post(
        f"/v1/professionals/{prof_id}/blackouts",
        json={
            "start_at": slot_start.isoformat(),
            "end_at": (slot_start + timedelta(hours=2)).isoformat(),
            "reason": "Rejected request",
        },
        headers=data["owner_headers"],
    )
    blackout_id = int(create_bo.json()["message"].split("BlackoutID = ")[1].rstrip("."))

    reject_resp = await client.post(
        f"/v1/blackouts/{blackout_id}/reject",
        headers=data["owner_headers"],
    )
    assert reject_resp.status_code == 200

    async with db_module.engine.connect() as conn:
        status_q = await conn.execute(
            text("SELECT status FROM waitlist_entries WHERE id = :id"),
            {"id": entry_id},
        )
        assert status_q.scalar() == "IN_QUEUE"


@pytest.mark.asyncio
async def test_approve_already_accepted_or_rejected_blackout_guards(client):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    org_id = data["org"]["id"]

    prof_resp = await client.post(
        "/v1/professionals",
        json={
            "organization_id": org_id,
            "user_id": data["owner"]["id"],
            "name": unique_name("ProGuard"),
            "buffer_time_minutes": 0,
            "is_active": True,
        },
        headers=data["owner_headers"],
    )
    prof_id = int(prof_resp.json()["message"].split("PfID = ")[1].split(",")[0])
    seeded = await _seed_waitlist_fixtures(org_id)

    day_1 = (datetime.now(UTC) + timedelta(days=15)).replace(
        hour=10, minute=0, second=0, microsecond=0, tzinfo=None
    )
    day_2 = day_1 + timedelta(days=1)

    # Seed an OFFERED entry on day_1 and an IN_QUEUE entry on day_2
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO waitlist_entries (
                    org_id, professional_id, start_at, customer_id, status, joined_at, expires_at
                )
                VALUES (:org_id, :prof_id, :s1, :cust_id, 'OFFERED', :joined, :exp)
                """
            ),
            {
                "org_id": org_id,
                "prof_id": prof_id,
                "s1": day_1,
                "cust_id": seeded["customer_id"],
                "joined": day_1 - timedelta(hours=2),
                "exp": day_1 + timedelta(hours=1),
            },
        )
        offered_q = await conn.execute(
            text(
                "SELECT id FROM waitlist_entries WHERE org_id = :org_id ORDER BY id DESC LIMIT 1"
            ),
            {"org_id": org_id},
        )
        offered_entry_id = offered_q.scalar()

    # Create and approve blackout 1 -> cancels OFFERED entry with actor_user_id == owner
    bo1_resp = await client.post(
        f"/v1/professionals/{prof_id}/blackouts",
        json={
            "start_at": day_1.isoformat(),
            "end_at": (day_1 + timedelta(hours=2)).isoformat(),
            "reason": "Window 1",
        },
        headers=data["owner_headers"],
    )
    bo1_id = int(bo1_resp.json()["message"].split("BlackoutID = ")[1].rstrip("."))

    app1 = await client.post(
        f"/v1/blackouts/{bo1_id}/approve", headers=data["owner_headers"]
    )
    assert app1.status_code == 200

    # Approve blackout 1 again -> 200 idempotent, NO duplicate audit logs
    app1_repeat = await client.post(
        f"/v1/blackouts/{bo1_id}/approve", headers=data["owner_headers"]
    )
    assert app1_repeat.status_code == 200

    async with db_module.engine.connect() as conn:
        bo_audit_q = await conn.execute(
            text(
                """
                SELECT COUNT(*) FROM audit_logs
                WHERE entity_type = 'BLACKOUT' AND entity_id = :bo_id AND action = 'UPDATE'
                """
            ),
            {"bo_id": bo1_id},
        )
        assert bo_audit_q.scalar() == 1

        wl_audit_q = await conn.execute(
            text(
                """
                SELECT actor_user_id FROM audit_logs
                WHERE entity_type = 'WAITLIST_ENTRY' AND entity_id = :entry_id AND action = 'CANCEL'
                """
            ),
            {"entry_id": offered_entry_id},
        )
        assert wl_audit_q.scalar() == data["owner"]["id"]

    # Create blackout 2, reject it, then add an IN_QUEUE entry and try to approve -> 409, queue untouched
    bo2_resp = await client.post(
        f"/v1/professionals/{prof_id}/blackouts",
        json={
            "start_at": day_2.isoformat(),
            "end_at": (day_2 + timedelta(hours=2)).isoformat(),
            "reason": "Window 2",
        },
        headers=data["owner_headers"],
    )
    bo2_id = int(bo2_resp.json()["message"].split("BlackoutID = ")[1].rstrip("."))

    rej2 = await client.post(
        f"/v1/blackouts/{bo2_id}/reject", headers=data["owner_headers"]
    )
    assert rej2.status_code == 200

    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO waitlist_entries (
                    org_id, professional_id, start_at, customer_id, status, joined_at
                )
                VALUES (:org_id, :prof_id, :s2, :cust_id, 'IN_QUEUE', :joined)
                """
            ),
            {
                "org_id": org_id,
                "prof_id": prof_id,
                "s2": day_2,
                "cust_id": seeded["customer_id"],
                "joined": day_2 - timedelta(hours=2),
            },
        )
        in_queue_q = await conn.execute(
            text(
                "SELECT id FROM waitlist_entries WHERE org_id = :org_id ORDER BY id DESC LIMIT 1"
            ),
            {"org_id": org_id},
        )
        in_queue_id = in_queue_q.scalar()

    app2_after_reject = await client.post(
        f"/v1/blackouts/{bo2_id}/approve", headers=data["owner_headers"]
    )
    assert app2_after_reject.status_code == 409

    async with db_module.engine.connect() as conn:
        status_q = await conn.execute(
            text("SELECT status FROM waitlist_entries WHERE id = :id"),
            {"id": in_queue_id},
        )
        assert status_q.scalar() == "IN_QUEUE"


# ==========================================
# Panel Read & Notice Routes
# ==========================================


@pytest.mark.asyncio
async def test_panel_pending_offers_filters_expired_and_other_org_and_computes_remaining(
    client,
):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    org_a = await setup_org_with_owner(client, root_headers)
    org_b = await setup_org_with_owner(client, root_headers)

    seeded_a1 = await _seed_waitlist_fixtures(org_a["org"]["id"])
    seeded_a2 = await _seed_waitlist_fixtures(org_a["org"]["id"])
    seeded_b = await _seed_waitlist_fixtures(org_b["org"]["id"])

    fixed_now = datetime(2026, 12, 31, 10, 0, 0)
    slot_a = datetime(2026, 12, 31, 14, 0, 0)
    slot_b = datetime(2026, 12, 31, 15, 0, 0)

    # Seed:
    # 1) Org A active offer expiring in 300s -> MUST appear with seconds_remaining == 300
    # 2) Org A expired offer (expires_at < fixed_now) -> MUST NOT appear
    # 3) Org B active offer -> MUST NOT appear for Org A
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO waitlist_entries (
                    org_id, professional_id, start_at, customer_id, status, joined_at, expires_at
                )
                VALUES
                    (:org_a, :prof_a1, :slot_a, :cust_a1, 'OFFERED', :joined, :exp_valid),
                    (:org_a, :prof_a2, :slot_a, :cust_a2, 'OFFERED', :joined, :exp_past),
                    (:org_b, :prof_b, :slot_b, :cust_b, 'OFFERED', :joined, :exp_valid)
                """
            ),
            {
                "org_a": org_a["org"]["id"],
                "prof_a1": seeded_a1["professional_id"],
                "cust_a1": seeded_a1["customer_id"],
                "prof_a2": seeded_a2["professional_id"],
                "cust_a2": seeded_a2["customer_id"],
                "org_b": org_b["org"]["id"],
                "prof_b": seeded_b["professional_id"],
                "cust_b": seeded_b["customer_id"],
                "slot_a": slot_a,
                "slot_b": slot_b,
                "joined": fixed_now - timedelta(hours=1),
                "exp_valid": fixed_now + timedelta(seconds=300),
                "exp_past": fixed_now - timedelta(seconds=10),
            },
        )

    with patch.object(waitlist_service, "datetime") as mock_dt:
        mock_dt.now.return_value = fixed_now.replace(tzinfo=UTC)
        resp = await client.get("/v1/waitlist/offers", headers=org_a["owner_headers"])

    assert resp.status_code == 200
    items = resp.json()
    assert len(items) == 1
    assert items[0]["customer_id"] == seeded_a1["customer_id"]
    assert items[0]["seconds_remaining"] == 300


@pytest.mark.asyncio
async def test_panel_open_queues_tracks_cooldown_and_reorders_after_decline(client):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    org_id = data["org"]["id"]

    seeded_1 = await _seed_waitlist_fixtures(org_id)
    seeded_2 = await _seed_waitlist_fixtures(org_id)

    slot_naive = datetime(2026, 12, 31, 16, 0, 0)
    appt_id = await _occupy_slot_with_other_customer(
        org_id=org_id,
        professional_id=seeded_1["professional_id"],
        procedure_id=seeded_1["procedure_id"],
        start_at_naive=slot_naive,
    )

    # Join customer 1 first, then customer 2
    r1 = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded_1["professional_id"],
            "customer_id": seeded_1["customer_id"],
            "start_at": "2026-12-31T16:00:00Z",
        },
        headers=data["owner_headers"],
    )
    r2 = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded_1["professional_id"],
            "customer_id": seeded_2["customer_id"],
            "start_at": "2026-12-31T16:00:00Z",
        },
        headers=data["owner_headers"],
    )
    e1_id = r1.json()["id"]
    e2_id = r2.json()["id"]

    # Put customer 1 in cooldown and check queue positions:
    # customer 1 stays position=1 with in_cooldown=True; customer 2 is position=2 with in_cooldown=False
    now_utc = datetime.now(UTC).replace(microsecond=0)
    now_naive = now_utc.replace(tzinfo=None)
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE waitlist_entries SET joined_at = :j1, next_offer_at = :cd WHERE id = :id1"
            ),
            {
                "j1": now_naive - timedelta(minutes=20),
                "cd": now_naive + timedelta(minutes=5),
                "id1": e1_id,
            },
        )
        await conn.execute(
            text("UPDATE waitlist_entries SET joined_at = :j2 WHERE id = :id2"),
            {"j2": now_naive - timedelta(minutes=10), "id2": e2_id},
        )

    q_resp = await client.get(
        f"/v1/waitlist/queues?professional_id={seeded_1['professional_id']}",
        headers=data["owner_headers"],
    )
    assert q_resp.status_code == 200
    queue_items = q_resp.json()
    assert [(i["id"], i["position"], i["in_cooldown"]) for i in queue_items] == [
        (e1_id, 1, True),
        (e2_id, 2, False),
    ]

    # Now make customer 1 OFFERED, decline it -> customer 1 gets new joined_at and drops behind customer 2
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE waitlist_entries SET status = 'OFFERED', expires_at = '2099-01-01 00:00:00', next_offer_at = NULL WHERE id = :id1"
            ),
            {"id1": e1_id},
        )

    decline_resp = await client.post(
        f"/v1/waitlist/{e1_id}/decline",
        headers=data["owner_headers"],
    )
    assert decline_resp.status_code == 200

    q_after_decline = await client.get(
        f"/v1/waitlist/queues?professional_id={seeded_1['professional_id']}",
        headers=data["owner_headers"],
    )
    after_items = q_after_decline.json()
    assert [i["id"] for i in after_items] == [e2_id, e1_id]
    assert after_items[0]["position"] == 1
    assert after_items[1]["position"] == 2
    assert after_items[1]["in_cooldown"] is True


@pytest.mark.asyncio
async def test_panel_notices_pagination_filtering_and_idempotent_notify(client):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    org_a = await setup_org_with_owner(client, root_headers)
    org_b = await setup_org_with_owner(client, root_headers)

    staff_a = await api_create_staff(client, org_a["owner_headers"], org_a["org"]["id"])
    staff_a_headers = await api_login_headers(
        client, staff_a["email"], staff_a["password"]
    )

    seeded_a = await _seed_waitlist_fixtures(org_a["org"]["id"])
    slot = datetime(2026, 12, 31, 17, 0, 0)

    # Seed 5 rows in Org A:
    # - 3 valid notifiable rows (SLOT_BOOKED, SCHEDULE_CANCELLED, MAX_ATTEMPTS_REACHED)
    # - 1 REMOVED_BY_ORGANIZATION (must NOT appear)
    # - 1 IN_QUEUE (must NOT appear, and notify must return 409)
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO waitlist_entries (
                    org_id, professional_id, start_at, customer_id, status, exit_reason, joined_at
                )
                VALUES
                    (:org_a, :prof, :s1, :cust, 'CLOSED', 'SLOT_BOOKED', :joined),
                    (:org_a, :prof, :s2, :cust, 'CANCELLED', 'SCHEDULE_CANCELLED', :joined),
                    (:org_a, :prof, :s3, :cust, 'CANCELLED', 'MAX_ATTEMPTS_REACHED', :joined),
                    (:org_a, :prof, :s4, :cust, 'CANCELLED', 'REMOVED_BY_ORGANIZATION', :joined),
                    (:org_a, :prof, :s5, :cust, 'IN_QUEUE', NULL, :joined)
                """
            ),
            {
                "org_a": org_a["org"]["id"],
                "prof": seeded_a["professional_id"],
                "cust": seeded_a["customer_id"],
                "s1": slot,
                "s2": slot + timedelta(hours=1),
                "s3": slot + timedelta(hours=2),
                "s4": slot + timedelta(hours=3),
                "s5": slot + timedelta(hours=4),
                "joined": slot - timedelta(days=1),
            },
        )
        rows_q = await conn.execute(
            text(
                "SELECT id, status, exit_reason FROM waitlist_entries WHERE org_id = :org_a ORDER BY id ASC"
            ),
            {"org_a": org_a["org"]["id"]},
        )
        seeded_rows = [dict(r) for r in rows_q.mappings().all()]

    notifiable_ids = [r["id"] for r in seeded_rows[:3]]
    removed_id = seeded_rows[3]["id"]
    in_queue_id = seeded_rows[4]["id"]

    # Paginated fetch: page 1 (limit=2, offset=0) and page 2 (limit=2, offset=2)
    page_1 = await client.get(
        "/v1/waitlist/notices?limit=2&offset=0", headers=staff_a_headers
    )
    page_2 = await client.get(
        "/v1/waitlist/notices?limit=2&offset=2", headers=staff_a_headers
    )

    assert page_1.status_code == 200
    assert page_2.status_code == 200
    body_1 = page_1.json()
    body_2 = page_2.json()

    assert body_1["total"] == 3
    assert body_2["total"] == 3
    fetched_ids = [i["id"] for i in body_1["items"]] + [
        i["id"] for i in body_2["items"]
    ]
    assert fetched_ids == notifiable_ids
    assert removed_id not in fetched_ids

    # Notify on IN_QUEUE returns 409 and does not set notified_at
    bad_notify = await client.post(
        f"/v1/waitlist/{in_queue_id}/notify", headers=staff_a_headers
    )
    assert bad_notify.status_code == 409

    # Notify by wrong org returns 404; notify by ROOT returns 403
    wrong_org_notify = await client.post(
        f"/v1/waitlist/{notifiable_ids[0]}/notify",
        headers=org_b["owner_headers"],
    )
    assert wrong_org_notify.status_code == 404

    root_notify = await client.post(
        f"/v1/waitlist/{notifiable_ids[0]}/notify",
        headers=root_headers,
    )
    assert root_notify.status_code == 403

    # Valid notify sets notified_at and preserves it on second call; entry disappears from notices list
    t0 = datetime(2026, 12, 31, 12, 0, 0)
    t1 = datetime(2026, 12, 31, 12, 10, 0)

    with patch.object(waitlist_service, "datetime") as mock_dt:
        mock_dt.now.return_value = t0.replace(tzinfo=UTC)
        first_notify = await client.post(
            f"/v1/waitlist/{notifiable_ids[0]}/notify",
            headers=staff_a_headers,
        )

    assert first_notify.status_code == 200
    first_notified_at = first_notify.json()["notified_at"]
    assert first_notified_at == t0.isoformat()

    with patch.object(waitlist_service, "datetime") as mock_dt:
        mock_dt.now.return_value = t1.replace(tzinfo=UTC)
        second_notify = await client.post(
            f"/v1/waitlist/{notifiable_ids[0]}/notify",
            headers=staff_a_headers,
        )

    assert second_notify.status_code == 200
    assert second_notify.json()["notified_at"] == first_notified_at

    after_list = await client.get("/v1/waitlist/notices", headers=staff_a_headers)
    assert after_list.json()["total"] == 2
    assert [i["id"] for i in after_list.json()["items"]] == notifiable_ids[1:]


@pytest.mark.asyncio
async def test_panel_get_endpoints_enforce_permissions_tenant_isolation_and_professional_filter(
    client,
):
    """
    Verifies for GET /v1/waitlist/offers, /queues, and /notices:
    - ROOT receives 403 on all three read endpoints.
    - Multi-tenant isolation: Org A never sees Org B's queues or notices.
    - Query parameter `professional_id` filters /offers and /queues accurately.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    org_a = await setup_org_with_owner(client, root_headers)
    org_b = await setup_org_with_owner(client, root_headers)

    # ROOT receives 403 on all 3 GET endpoints
    for endpoint in (
        "/v1/waitlist/offers",
        "/v1/waitlist/queues",
        "/v1/waitlist/notices",
    ):
        root_resp = await client.get(endpoint, headers=root_headers)
        assert root_resp.status_code == 403

    # Seed 2 professionals in Org A and 1 in Org B
    seeded_a1 = await _seed_waitlist_fixtures(org_a["org"]["id"])
    seeded_a2 = await _seed_waitlist_fixtures(org_a["org"]["id"])
    seeded_b = await _seed_waitlist_fixtures(org_b["org"]["id"])

    fixed_now = datetime(2026, 12, 31, 10, 0, 0)
    slot = datetime(2026, 12, 31, 18, 0, 0)

    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO waitlist_entries (
                    org_id, professional_id, start_at, customer_id, status, exit_reason, joined_at, expires_at
                )
                VALUES
                    -- Offers in Org A (prof 1 and prof 2)
                    (:org_a, :prof_a1, :slot, :cust_a1, 'OFFERED', NULL, :joined, :exp),
                    (:org_a, :prof_a2, :slot, :cust_a2, 'OFFERED', NULL, :joined, :exp),
                    -- Queues in Org A (prof 1 and prof 2) + Org B
                    (:org_a, :prof_a1, :slot, :cust_a2, 'IN_QUEUE', NULL, :joined, NULL),
                    (:org_a, :prof_a2, :slot, :cust_a1, 'IN_QUEUE', NULL, :joined, NULL),
                    (:org_b, :prof_b, :slot, :cust_b, 'IN_QUEUE', NULL, :joined, NULL),
                    -- Notices in Org A and Org B
                    (:org_a, :prof_a1, :slot, :cust_a1, 'CLOSED', 'SLOT_BOOKED', :joined, NULL),
                    (:org_b, :prof_b, :slot, :cust_b, 'CLOSED', 'SLOT_BOOKED', :joined, NULL)
                """
            ),
            {
                "org_a": org_a["org"]["id"],
                "prof_a1": seeded_a1["professional_id"],
                "cust_a1": seeded_a1["customer_id"],
                "prof_a2": seeded_a2["professional_id"],
                "cust_a2": seeded_a2["customer_id"],
                "org_b": org_b["org"]["id"],
                "prof_b": seeded_b["professional_id"],
                "cust_b": seeded_b["customer_id"],
                "slot": slot,
                "joined": fixed_now - timedelta(hours=1),
                "exp": fixed_now + timedelta(minutes=10),
            },
        )

    # Filter `professional_id` on /offers
    with patch.object(waitlist_service, "datetime") as mock_dt:
        mock_dt.now.return_value = fixed_now.replace(tzinfo=UTC)
        offers_all = await client.get(
            "/v1/waitlist/offers", headers=org_a["owner_headers"]
        )
        offers_p1 = await client.get(
            f"/v1/waitlist/offers?professional_id={seeded_a1['professional_id']}",
            headers=org_a["owner_headers"],
        )

    assert len(offers_all.json()) == 2
    assert len(offers_p1.json()) == 1
    assert offers_p1.json()[0]["professional_id"] == seeded_a1["professional_id"]

    # Tenant isolation + `professional_id` filter on /queues
    queues_all_a = await client.get(
        "/v1/waitlist/queues", headers=org_a["owner_headers"]
    )
    queues_p2_a = await client.get(
        f"/v1/waitlist/queues?professional_id={seeded_a2['professional_id']}",
        headers=org_a["owner_headers"],
    )

    assert len(queues_all_a.json()) == 2
    assert all(q["org_id"] == org_a["org"]["id"] for q in queues_all_a.json())
    assert len(queues_p2_a.json()) == 1
    assert queues_p2_a.json()[0]["professional_id"] == seeded_a2["professional_id"]

    # Tenant isolation on /notices
    notices_a = await client.get("/v1/waitlist/notices", headers=org_a["owner_headers"])
    assert notices_a.status_code == 200
    assert notices_a.json()["total"] == 1
    assert notices_a.json()["items"][0]["org_id"] == org_a["org"]["id"]


# ==========================================
# Tests for Audit Trail Verification
# ==========================================


@pytest.mark.asyncio
async def test_audit_logs_for_remove_decline_with_chain_and_confirm(client):
    """
    Verifies exact audit_logs fields (organization_id, actor_user_id,
    action, entity_type, entity_id, metadata.trigger) for REMOVE, DECLINE (+ chained OFFER),
    and CONFIRM (+ created APPOINTMENT).
    """
    import json

    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    org_id = data["org"]["id"]

    staff = await api_create_staff(client, data["owner_headers"], org_id)
    staff_headers = await api_login_headers(client, staff["email"], staff["password"])
    staff_id = staff["id"]

    seeded_1 = await _seed_waitlist_fixtures(org_id)
    seeded_2 = await _seed_waitlist_fixtures(org_id)
    seeded_3 = await _seed_waitlist_fixtures(org_id)

    slot_naive = datetime(2026, 12, 31, 19, 0, 0)
    appt_id = await _occupy_slot_with_other_customer(
        org_id=org_id,
        professional_id=seeded_1["professional_id"],
        procedure_id=seeded_1["procedure_id"],
        start_at_naive=slot_naive,
    )

    # Create 3 entries for the same slot
    created_ids = []
    for s in (seeded_1, seeded_2, seeded_3):
        resp = await client.post(
            "/v1/waitlist",
            json={
                "professional_id": seeded_1["professional_id"],
                "customer_id": s["customer_id"],
                "start_at": "2026-12-31T19:00:00Z",
            },
            headers=staff_headers,
        )
        assert resp.status_code == 201
        created_ids.append(resp.json()["id"])

    e1_id, e2_id, e3_id = created_ids

    # REMOVE on e3 -> audit REMOVE with entity_id == e3_id
    rem_resp = await client.post(f"/v1/waitlist/{e3_id}/remove", headers=staff_headers)
    assert rem_resp.status_code == 200

    # Free slot and set e1 to OFFERED
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text("UPDATE appointments SET status = 'CANCELLED' WHERE id = :id"),
            {"id": appt_id},
        )
        await conn.execute(
            text(
                """
                UPDATE waitlist_entries
                SET status = 'OFFERED', expires_at = '2099-01-01 00:00:00'
                WHERE id = :id
                """
            ),
            {"id": e1_id},
        )

    # DECLINE on e1 -> audit DECLINE (entity_id == e1_id) + chained OFFER (entity_id == e2_id, trigger == 'offer_declined')
    dec_resp = await client.post(f"/v1/waitlist/{e1_id}/decline", headers=staff_headers)
    assert dec_resp.status_code == 200

    # CONFIRM on e2 -> audit CONFIRM (entity_id == e2_id) + CREATE APPOINTMENT
    conf_resp = await client.post(
        f"/v1/waitlist/{e2_id}/confirm",
        json={"procedure_id": seeded_1["procedure_id"]},
        headers=staff_headers,
    )
    assert conf_resp.status_code == 201
    new_appt_id = conf_resp.json()["appointment"]["id"]

    async with db_module.engine.connect() as conn:
        logs_q = await conn.execute(
            text(
                """
                SELECT organization_id, actor_user_id, action, entity_type, entity_id, metadata
                FROM audit_logs
                WHERE organization_id = :org_id
                ORDER BY id ASC
                """
            ),
            {"org_id": org_id},
        )
        logs = [dict(r) for r in logs_q.mappings().all()]

    def _find_log(action: str, entity_type: str, entity_id: int) -> dict | None:
        for row in logs:
            if (
                row["action"] == action
                and row["entity_type"] == entity_type
                and int(row["entity_id"]) == entity_id
            ):
                return row
        return None

    remove_log = _find_log("REMOVE", "WAITLIST_ENTRY", e3_id)
    assert remove_log is not None
    assert remove_log["actor_user_id"] == staff_id

    decline_log = _find_log("DECLINE", "WAITLIST_ENTRY", e1_id)
    assert decline_log is not None
    assert decline_log["actor_user_id"] == staff_id

    chained_offer_log = _find_log("OFFER", "WAITLIST_ENTRY", e2_id)
    assert chained_offer_log is not None
    assert chained_offer_log["actor_user_id"] == staff_id
    meta = (
        json.loads(chained_offer_log["metadata"])
        if isinstance(chained_offer_log["metadata"], str)
        else chained_offer_log["metadata"]
    )
    assert meta["trigger"] == "offer_declined"
    assert meta["declined_entry_id"] == e1_id

    confirm_log = _find_log("CONFIRM", "WAITLIST_ENTRY", e2_id)
    assert confirm_log is not None
    assert confirm_log["actor_user_id"] == staff_id

    appt_create_log = _find_log("CREATE", "APPOINTMENT", new_appt_id)
    assert appt_create_log is not None
    assert appt_create_log["actor_user_id"] == staff_id


# ==========================================
# End-to-End & Concurrency Tests
# ==========================================


@pytest.mark.asyncio
async def test_e2e_full_waitlist_lifecycle_cancel_expire_reoffer_and_confirm(client):
    """
    Full lifecycle:
    - Slot booked + 3 customers (A, B, C) in queue ordered by joined_at.
    - Cancel appointment -> A receives OFFERED.
    - A expires (unviewed) -> A returns to IN_QUEUE with cooldown & unseen_expirations=1,
      and B immediately receives OFFERED.
    - B confirms -> B becomes CONFIRMED, A and C are closed with SLOT_BOOKED,
      1 SCHEDULED appointment exists for B, and slot has 0 active queue entries.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    org_id = data["org"]["id"]

    seeded_a = await _seed_waitlist_fixtures(org_id)
    seeded_b = await _seed_waitlist_fixtures(org_id)
    seeded_c = await _seed_waitlist_fixtures(org_id)

    slot_utc = datetime.now(UTC).replace(microsecond=0) + timedelta(days=20)
    slot_naive = slot_utc.replace(tzinfo=None)

    appt_id = await _occupy_slot_with_other_customer(
        org_id=org_id,
        professional_id=seeded_a["professional_id"],
        procedure_id=seeded_a["procedure_id"],
        start_at_naive=slot_naive,
    )

    # Enqueue A, B, C in deterministic joined_at order
    entry_ids = []
    for idx, s in enumerate((seeded_a, seeded_b, seeded_c)):
        resp = await client.post(
            "/v1/waitlist",
            json={
                "professional_id": seeded_a["professional_id"],
                "customer_id": s["customer_id"],
                "start_at": slot_utc.isoformat(),
            },
            headers=data["owner_headers"],
        )
        assert resp.status_code == 201
        eid = resp.json()["id"]
        entry_ids.append(eid)
        async with db_module.engine.begin() as conn:
            await conn.execute(
                text("UPDATE waitlist_entries SET joined_at = :j WHERE id = :id"),
                {"j": slot_naive - timedelta(hours=5 - idx), "id": eid},
            )

    id_a, id_b, id_c = entry_ids

    # Cancel the initial appointment so A receives an offer.
    cancel_resp = await client.delete(
        f"/v1/appointments/{appt_id}", headers=data["owner_headers"]
    )
    assert cancel_resp.status_code == 200

    async with db_module.engine.connect() as conn:
        st_q = await conn.execute(
            text("SELECT id, status FROM waitlist_entries WHERE id IN (:a, :b, :c)"),
            {"a": id_a, "b": id_b, "c": id_c},
        )
        statuses_step1 = {r["id"]: r["status"] for r in st_q.mappings().all()}
    assert statuses_step1 == {id_a: "OFFERED", id_b: "IN_QUEUE", id_c: "IN_QUEUE"}

    # Set A's expiration to an isolated historical timestamp (2015-06-10)
    # so expire_overdue_offers never picks up rows from other tests regardless of real clock
    exp_now = datetime(2015, 6, 10, 10, 0, 0)
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text("UPDATE waitlist_entries SET expires_at = :past WHERE id = :id"),
            {"past": exp_now - timedelta(minutes=1), "id": id_a},
        )

    exp_summary = await waitlist_service.expire_overdue_offers(
        now=exp_now,
        db_engine=db_module.engine,
    )
    assert exp_summary["processed"] == 1
    assert exp_summary["offers_sent"] == 1

    # Advance B's new offer expiration to current real UTC+15m so confirmation succeeds.
    future_exp = datetime.now(UTC).replace(tzinfo=None) + timedelta(minutes=15)
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text("UPDATE waitlist_entries SET expires_at = :future WHERE id = :id"),
            {"future": future_exp, "id": id_b},
        )

    async with db_module.engine.connect() as conn:
        st2_q = await conn.execute(
            text(
                "SELECT id, status, unseen_expirations FROM waitlist_entries WHERE id IN (:a, :b, :c)"
            ),
            {"a": id_a, "b": id_b, "c": id_c},
        )
        rows_step2 = {r["id"]: dict(r) for r in st2_q.mappings().all()}
    assert rows_step2[id_a]["status"] == "IN_QUEUE"
    assert rows_step2[id_a]["unseen_expirations"] == 1
    assert rows_step2[id_b]["status"] == "OFFERED"
    assert rows_step2[id_c]["status"] == "IN_QUEUE"

    # Confirm B; B becomes CONFIRMED and A and C become CLOSED (SLOT_BOOKED).
    confirm_resp = await client.post(
        f"/v1/waitlist/{id_b}/confirm",
        json={"procedure_id": seeded_a["procedure_id"]},
        headers=data["owner_headers"],
    )
    assert confirm_resp.status_code == 201

    async with db_module.engine.connect() as conn:
        final_q = await conn.execute(
            text(
                "SELECT id, status, exit_reason FROM waitlist_entries WHERE id IN (:a, :b, :c)"
            ),
            {"a": id_a, "b": id_b, "c": id_c},
        )
        final_rows = {r["id"]: dict(r) for r in final_q.mappings().all()}

        appt_q = await conn.execute(
            text(
                """
                SELECT COUNT(*) FROM appointments
                WHERE organization_id = :org_id
                  AND professional_id = :prof_id
                  AND customer_id = :cust_b
                  AND start_at = :slot
                  AND status = 'SCHEDULED'
                """
            ),
            {
                "org_id": org_id,
                "prof_id": seeded_a["professional_id"],
                "cust_b": seeded_b["customer_id"],
                "slot": slot_naive,
            },
        )
        b_appt_count = appt_q.scalar()

    assert final_rows[id_b]["status"] == "CONFIRMED"
    assert final_rows[id_b]["exit_reason"] == "CONFIRMED"
    assert final_rows[id_a]["status"] == "CLOSED"
    assert final_rows[id_a]["exit_reason"] == "SLOT_BOOKED"
    assert final_rows[id_c]["status"] == "CLOSED"
    assert final_rows[id_c]["exit_reason"] == "SLOT_BOOKED"
    assert b_appt_count == 1
    assert (
        resolve_slot_status(list(final_rows.values()), has_appointment=True)
        == SlotState.CONFIRMED
    )


@pytest.mark.asyncio
async def test_same_customer_in_two_different_slots_operates_independently(client):
    """
    The same customer joins the waitlist for two distinct time slots.
    Cancelling the first slot offers only that slot; cancelling the second slot
    later offers the second slot independently without affecting the first.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    org_id = data["org"]["id"]

    seeded = await _seed_waitlist_fixtures(org_id)

    slot_1_utc = datetime.now(UTC).replace(microsecond=0) + timedelta(days=21)
    slot_2_utc = slot_1_utc + timedelta(hours=2)

    appt_1_id = await _occupy_slot_with_other_customer(
        org_id=org_id,
        professional_id=seeded["professional_id"],
        procedure_id=seeded["procedure_id"],
        start_at_naive=slot_1_utc.replace(tzinfo=None),
    )
    appt_2_id = await _occupy_slot_with_other_customer(
        org_id=org_id,
        professional_id=seeded["professional_id"],
        procedure_id=seeded["procedure_id"],
        start_at_naive=slot_2_utc.replace(tzinfo=None),
    )

    # Same customer joins both slots -> both succeed (201)
    w1 = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded["professional_id"],
            "customer_id": seeded["customer_id"],
            "start_at": slot_1_utc.isoformat(),
        },
        headers=data["owner_headers"],
    )
    w2 = await client.post(
        "/v1/waitlist",
        json={
            "professional_id": seeded["professional_id"],
            "customer_id": seeded["customer_id"],
            "start_at": slot_2_utc.isoformat(),
        },
        headers=data["owner_headers"],
    )
    assert w1.status_code == 201
    assert w2.status_code == 201
    entry_1_id = w1.json()["id"]
    entry_2_id = w2.json()["id"]

    # Cancel appointment 1 -> only entry 1 becomes OFFERED; entry 2 stays IN_QUEUE
    c1 = await client.delete(
        f"/v1/appointments/{appt_1_id}", headers=data["owner_headers"]
    )
    assert c1.status_code == 200

    async with db_module.engine.connect() as conn:
        q1 = await conn.execute(
            text(
                "SELECT id, status, expires_at FROM waitlist_entries WHERE id IN (:e1, :e2)"
            ),
            {"e1": entry_1_id, "e2": entry_2_id},
        )
        after_c1 = {r["id"]: dict(r) for r in q1.mappings().all()}

    assert after_c1[entry_1_id]["status"] == "OFFERED"
    assert after_c1[entry_2_id]["status"] == "IN_QUEUE"
    entry_1_original_expires = after_c1[entry_1_id]["expires_at"]

    # Cancel appointment 2 -> entry 2 becomes OFFERED; entry 1 remains untouched
    c2 = await client.delete(
        f"/v1/appointments/{appt_2_id}", headers=data["owner_headers"]
    )
    assert c2.status_code == 200

    async with db_module.engine.connect() as conn:
        q2 = await conn.execute(
            text(
                "SELECT id, status, expires_at FROM waitlist_entries WHERE id IN (:e1, :e2)"
            ),
            {"e1": entry_1_id, "e2": entry_2_id},
        )
        after_c2 = {r["id"]: dict(r) for r in q2.mappings().all()}

    assert after_c2[entry_1_id]["status"] == "OFFERED"
    assert after_c2[entry_1_id]["expires_at"] == entry_1_original_expires
    assert after_c2[entry_2_id]["status"] == "OFFERED"
    assert after_c2[entry_2_id]["expires_at"] is not None


@pytest.mark.asyncio
async def test_second_active_appointment_on_same_slot_returns_409(client):
    """
    Replaces legacy duplicate-appointments test:
    With `uq_prof_active_slot (professional_id, active_slot)` enforced,
    attempting to book a second active appointment in an already occupied slot
    must fail with 409 Conflict, leaving only the original appointment active.
    """
    from app.api.v1.routes import appointments as appointments_route
    from app.api.v1.services import procedure_service, professional_service

    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    org_id = data["org"]["id"]

    seeded_1 = await _seed_waitlist_fixtures(org_id)
    seeded_2 = await _seed_waitlist_fixtures(org_id)

    slot_utc = datetime.now(UTC).replace(
        hour=10, minute=0, second=0, microsecond=0
    ) + timedelta(days=22)
    slot_naive = slot_utc.replace(tzinfo=None)
    weekday_num = slot_utc.weekday() + 1

    # Ensure professional has working hours and procedure link so domain validation passes (422 guard)
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO working_hours (professional_id, weekday, start_time, end_time, is_active)
                VALUES (:prof_id, :weekday, '08:00:00', '18:00:00', TRUE)
                """
            ),
            {"prof_id": seeded_1["professional_id"], "weekday": weekday_num},
        )
        await conn.execute(
            text(
                """
                INSERT INTO professional_procedures (organization_id, professional_id, procedure_id, is_active)
                VALUES (:org_id, :prof_id, :proc_id, TRUE)
                """
            ),
            {
                "org_id": org_id,
                "prof_id": seeded_1["professional_id"],
                "proc_id": seeded_1["procedure_id"],
            },
        )

    # First active appointment occupies the slot
    first_appt_id = await _occupy_slot_with_other_customer(
        org_id=org_id,
        professional_id=seeded_1["professional_id"],
        procedure_id=seeded_1["procedure_id"],
        start_at_naive=slot_naive,
    )

    async def _proc_dict(pid: int):
        res = await procedure_service.search_procedure_by_id(pid)
        return dict(res) if res is not None else None

    async def _prof_dict(pid: int):
        res = await professional_service.search_professional_by_id(pid)
        return dict(res) if res is not None else None

    # Second booking attempt via API for the exact same professional & slot must return 409
    with (
        patch.object(appointments_route, "search_procedure_by_id", new=_proc_dict),
        patch.object(appointments_route, "search_professional_by_id", new=_prof_dict),
    ):
        second_resp = await client.post(
            "/v1/appointments",
            json={
                "organization_id": org_id,
                "customer_id": seeded_2["customer_id"],
                "professional_id": seeded_1["professional_id"],
                "procedure_id": seeded_1["procedure_id"],
                "start_at": slot_utc.isoformat(),
                "status": "SCHEDULED",
            },
            headers=data["owner_headers"],
        )

    assert second_resp.status_code == 409

    # Verify only the first appointment exists as active in the slot
    async with db_module.engine.connect() as conn:
        active_q = await conn.execute(
            text(
                """
                SELECT id FROM appointments
                WHERE professional_id = :prof_id
                  AND active_slot = :slot
                """
            ),
            {"prof_id": seeded_1["professional_id"], "slot": slot_naive},
        )
        active_ids = [r[0] for r in active_q.all()]

    assert active_ids == [first_appt_id]


@pytest.mark.asyncio
async def test_concurrent_appointment_cancellation_and_offer_decline_single_active_offer(
    client,
):
    """
    Realistic race: An active OFFERED entry (customer 1) is declined at the
    exact same moment an appointment on the same slot is cancelled, with customer 2 and
    customer 3 waiting in IN_QUEUE. `lock_professional` + `FOR UPDATE` serialize both
    transactions so at most one OFFERED entry exists for the slot afterward.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    org_id = data["org"]["id"]

    seeded_1 = await _seed_waitlist_fixtures(org_id)
    seeded_2 = await _seed_waitlist_fixtures(org_id)
    seeded_3 = await _seed_waitlist_fixtures(org_id)

    slot_utc = datetime.now(UTC).replace(microsecond=0) + timedelta(days=23)
    slot_naive = slot_utc.replace(tzinfo=None)

    appt_id = await _occupy_slot_with_other_customer(
        org_id=org_id,
        professional_id=seeded_1["professional_id"],
        procedure_id=seeded_1["procedure_id"],
        start_at_naive=slot_naive,
    )

    entry_ids = []
    for s in (seeded_1, seeded_2, seeded_3):
        r = await client.post(
            "/v1/waitlist",
            json={
                "professional_id": seeded_1["professional_id"],
                "customer_id": s["customer_id"],
                "start_at": slot_utc.isoformat(),
            },
            headers=data["owner_headers"],
        )
        assert r.status_code == 201
        entry_ids.append(r.json()["id"])

    e1_id, _, _ = entry_ids

    # Put e1 into OFFERED state while appt_id is still SCHEDULED
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                UPDATE waitlist_entries
                SET status = 'OFFERED', expires_at = '2099-01-01 00:00:00'
                WHERE id = :id
                """
            ),
            {"id": e1_id},
        )

    cancel_resp, decline_resp = await asyncio.gather(
        client.delete(f"/v1/appointments/{appt_id}", headers=data["owner_headers"]),
        client.post(f"/v1/waitlist/{e1_id}/decline", headers=data["owner_headers"]),
    )

    statuses = sorted([cancel_resp.status_code, decline_resp.status_code])
    expected_outcomes = [[200, 200], [200, 409]]
    assert statuses in expected_outcomes, f"Unexpected race statuses: {statuses}"

    async with db_module.engine.connect() as conn:
        offered_q = await conn.execute(
            text(
                """
                SELECT COUNT(*) FROM waitlist_entries
                WHERE org_id = :org_id
                  AND professional_id = :prof_id
                  AND start_at = :slot
                  AND status = 'OFFERED'
                """
            ),
            {
                "org_id": org_id,
                "prof_id": seeded_1["professional_id"],
                "slot": slot_naive,
            },
        )
        offered_count = offered_q.scalar()

    if cancel_resp.status_code == 200:
        assert offered_count == 1
    else:
        assert offered_count <= 1


@pytest.mark.asyncio
async def test_unviewed_expiration_at_limit_cancels_with_max_unviewed_reached_and_frees_slot(
    client,
):
    """
    An OFFERED entry with viewed_at=None and unseen_expirations == max_attempts - 1
    expires -> transitions to CANCELLED with exit_reason='MAX_UNVIEWED_REACHED',
    attempts stays 0, and the slot returns to FREE when no other active entries remain.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    org_id = data["org"]["id"]

    seeded = await _seed_waitlist_fixtures(org_id)
    now = datetime(2015, 6, 16, 10, 0, 0)
    slot = datetime(2026, 12, 31, 22, 0, 0)

    # Default waitlist_max_attempts is 3 -> seed unseen_expirations = 2, attempts = 0, viewed_at = NULL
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
                    :joined, :past, NULL, 0, 2
                )
                """
            ),
            {
                "org_id": org_id,
                "prof_id": seeded["professional_id"],
                "slot": slot,
                "cust_id": seeded["customer_id"],
                "joined": now - timedelta(hours=3),
                "past": now - timedelta(minutes=1),
            },
        )
        eq = await conn.execute(
            text(
                "SELECT id FROM waitlist_entries WHERE org_id = :org_id ORDER BY id DESC LIMIT 1"
            ),
            {"org_id": org_id},
        )
        entry_id = eq.scalar()

    summary = await waitlist_service.expire_overdue_offers(
        now=now,
        db_engine=db_module.engine,
    )
    assert summary == {"processed": 1, "offers_sent": 0, "errors": 0}

    async with db_module.engine.connect() as conn:
        slot_q = await conn.execute(
            text("SELECT * FROM waitlist_entries WHERE id = :id"),
            {"id": entry_id},
        )
        entry_row = dict(slot_q.mappings().one())

    assert entry_row["status"] == "CANCELLED"
    assert entry_row["exit_reason"] == "MAX_UNVIEWED_REACHED"
    assert entry_row["attempts"] == 0
    assert entry_row["unseen_expirations"] == 3
    assert entry_row["viewed_at"] is None
    assert entry_row["expires_at"] is None
    assert resolve_slot_status([entry_row]) == SlotState.FREE
