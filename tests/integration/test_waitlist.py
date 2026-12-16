"""
Integration tests for /v1/waitlist routes.
"""

import asyncio

import pytest
from sqlalchemy import text

import app.database as db_module
from tests.conftest import (
    api_create_staff,
    api_login_headers,
    api_register_root,
    setup_org_with_owner,
    unique_email,
    unique_name,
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
            text("SELECT id FROM professionals WHERE organization_id = :org_id ORDER BY id DESC LIMIT 1"),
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
            text("SELECT id FROM procedures WHERE organization_id = :org_id ORDER BY id DESC LIMIT 1"),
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
            text("SELECT id FROM customers WHERE organization_id = :org_id ORDER BY id DESC LIMIT 1"),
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
        actor_headers = await api_login_headers(client, staff["email"], staff["password"])
        actor_id = staff["id"]

    seeded = await _seed_waitlist_fixtures(data["org"]["id"])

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
    staff_a_headers = await api_login_headers(client, staff_a["email"], staff_a["password"])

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
    staff_a_headers = await api_login_headers(client, staff_a["email"], staff_a["password"])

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

    assert response.status_code == 201, response.text


@pytest.mark.asyncio
async def test_create_waitlist_entry_duplicate_active_entry_returns_409(client):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded = await _seed_waitlist_fixtures(data["org"]["id"])
    payload = {
        "professional_id": seeded["professional_id"],
        "customer_id": seeded["customer_id"],
        "start_at": "2026-12-25T10:00:00Z",
    }

    first = await client.post("/v1/waitlist", json=payload, headers=data["owner_headers"])
    assert first.status_code == 201

    second = await client.post("/v1/waitlist", json=payload, headers=data["owner_headers"])
    assert second.status_code == 409


@pytest.mark.asyncio
async def test_create_waitlist_entry_concurrent_race_one_succeeds_one_returns_409(client):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded = await _seed_waitlist_fixtures(data["org"]["id"])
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