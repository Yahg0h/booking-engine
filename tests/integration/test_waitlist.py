"""
Integration tests for /v1/waitlist routes.
"""

import asyncio

import pytest
from sqlalchemy import text

import app.database as db_module
from app.api.v1.services.waitlist_rules import SlotState, resolve_slot_status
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


@pytest.mark.asyncio
async def test_remove_waitlist_entry_in_queue_preserves_others_and_frees_slot(client):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    staff = await api_create_staff(client, data["owner_headers"], data["org"]["id"])
    staff_headers = await api_login_headers(client, staff["email"], staff["password"])

    seeded_1 = await _seed_waitlist_fixtures(data["org"]["id"])
    # Create second customer under same org
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO customers (organization_id, name, email, phone, is_active)
                VALUES (:org_id, :name, :email, '11988888888', TRUE)
                """
            ),
            {"org_id": data["org"]["id"], "name": unique_name("Customer2"), "email": unique_email()},
        )
        cust2_q = await conn.execute(
            text("SELECT id FROM customers WHERE organization_id = :org_id ORDER BY id DESC LIMIT 1"),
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
            text("SELECT * FROM waitlist_entries WHERE id IN (:id1, :id2) ORDER BY id ASC"),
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
            text("SELECT status, exit_reason, expires_at FROM waitlist_entries WHERE id = :id"),
            {"id": entry_id},
        )
        row = row_q.mappings().one()

    assert row["status"] == "OFFERED"
    assert row["exit_reason"] is None
    assert row["expires_at"] is not None

@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_status", ["CLOSED", "CANCELLED", "CONFIRMED"])
async def test_remove_waitlist_entry_already_terminal_returns_409(client, terminal_status):
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    seeded = await _seed_waitlist_fixtures(data["org"]["id"])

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
    staff_a_headers = await api_login_headers(client, staff_a["email"], staff_a["password"])

    seeded_b = await _seed_waitlist_fixtures(org_b["org"]["id"])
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