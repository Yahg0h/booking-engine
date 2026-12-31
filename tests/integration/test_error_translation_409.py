"""
Integration tests for Error Translation:
- MySQL error 1062 (Duplicate entry) translates to 409 Conflict (never 500).
- MySQL error 1205 (Lock wait timeout exceeded) translates to 409 Conflict (never 500).
- Busy Redis slot lock returns 409 Conflict immediately.
- Waitlist endpoints also translate 1205 lock timeout to 409 Conflict.
"""

import asyncio
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.api.v1.routes import appointments as appointments_route
from app.api.v1.services import slot_lock
from app.database import DATABASE_URL, register_lock_wait_timeout
from tests.conftest import (
    api_login_headers,
    api_register_root,
)
from tests.integration.helpers import (
    search_procedure_as_dict,
    search_professional_as_dict,
    setup_appointment_prerequisites,
)


@pytest.mark.asyncio
async def test_redis_lock_held_returns_409_immediately(client):
    """
    When the Redis lock key is already held, POST /v1/appointments
    returns 409 Conflict immediately without hitting DB contention.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    setup = await setup_appointment_prerequisites(client, root_headers)

    target_start = datetime.now(UTC).replace(
        hour=10, minute=0, second=0, microsecond=0, tzinfo=None
    ) + timedelta(days=5)
    lock_key = slot_lock.slot_lock_key(setup["prof_id"], target_start)

    # Pre-acquire the Redis lock to simulate an in-flight concurrent request
    held_token = slot_lock.acquire(lock_key, ttl=8)
    assert held_token is not None

    try:
        start_time = time.monotonic()
        with (
            patch.object(
                appointments_route,
                "search_procedure_by_id",
                new=search_procedure_as_dict,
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
        elapsed = time.monotonic() - start_time

        assert resp.status_code == 409
        assert elapsed < 1.0
    finally:
        slot_lock.release(lock_key, held_token)


@pytest.mark.asyncio
async def test_mysql_1062_duplicate_entry_translates_to_409(client):
    """
    (1062): Even if availability_service is bypassed (simulating a stale read
    after Redis lock expiry), hitting uq_prof_active_slot (1062) translates to 409, never 500.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    setup = await setup_appointment_prerequisites(client, root_headers)

    target_start = datetime.now(UTC).replace(
        hour=11, minute=0, second=0, microsecond=0, tzinfo=None
    ) + timedelta(days=6)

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
        # First booking succeeds (201)
        first_resp = await client.post(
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
        assert first_resp.status_code == 201

        # Second booking bypasses availability_service so it reaches INSERT and triggers MySQL 1062
        with patch(
            "app.api.v1.services.availability_service.availability_service",
            new=AsyncMock(return_value=[target_start]),
        ):
            second_resp = await client.post(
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

    assert second_resp.status_code == 409


@pytest.mark.asyncio
async def test_mysql_1205_lock_wait_timeout_translates_to_409_in_appointments_and_waitlist(
    client,
):
    """
    (1205): When another DB transaction holds FOR UPDATE on the professional row,
    requests hitting InnoDB lock wait timeout (1205) return 409 Conflict instead of 500.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    setup = await setup_appointment_prerequisites(client, root_headers)

    target_start = datetime.now(UTC).replace(
        hour=14, minute=0, second=0, microsecond=0, tzinfo=None
    ) + timedelta(days=7)

    holder_engine = create_async_engine(DATABASE_URL, poolclass=NullPool)
    register_lock_wait_timeout(holder_engine)

    lock_acquired = asyncio.Event()
    release_lock_event = asyncio.Event()

    async def hold_professional_lock():
        async with holder_engine.begin() as conn:
            await conn.execute(
                text("SELECT id FROM professionals WHERE id = :id FOR UPDATE"),
                {"id": setup["prof_id"]},
            )
            lock_acquired.set()
            await release_lock_event.wait()

    holder_task = asyncio.create_task(hold_professional_lock())
    await lock_acquired.wait()

    try:
        # Test POST /v1/waitlist hitting 1205 on lock_professional -> must return 409
        waitlist_resp = await client.post(
            "/v1/waitlist",
            json={
                "professional_id": setup["prof_id"],
                "customer_id": setup["cust_id"],
                "start_at": target_start.replace(tzinfo=UTC).isoformat(),
            },
            headers=setup["owner_headers"],
        )
        assert waitlist_resp.status_code == 409

        # Test POST /v1/appointments hitting 1205 (with lock_professional active) -> must return 409
        with (
            patch.object(
                appointments_route,
                "search_procedure_by_id",
                new=search_procedure_as_dict,
            ),
            patch.object(
                appointments_route,
                "search_professional_by_id",
                new=search_professional_as_dict,
            ),
        ):
            appt_resp = await client.post(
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
        assert appt_resp.status_code == 409
    finally:
        release_lock_event.set()
        await holder_task
        await holder_engine.dispose()


@pytest.mark.asyncio
async def test_route_translates_1213_deadlock_to_409(client):
    """
    Verifies that MySQL error 1213 (Deadlock found when trying to get lock)
    inside a booking transaction is translated via `translate_db_conflict`
    into HTTP 409 Conflict instead of HTTP 500.
    """
    import pymysql
    from sqlalchemy.exc import OperationalError

    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    setup = await setup_appointment_prerequisites(client, root_headers)

    target_start = datetime.now(UTC).replace(
        hour=10, minute=0, second=0, microsecond=0, tzinfo=None
    ) + timedelta(days=45)

    deadlock_exc = OperationalError(
        "UPDATE professionals ...",
        {},
        pymysql.err.OperationalError(
            1213, "Deadlock found when trying to get lock; try restarting transaction"
        ),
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
        patch(
            "app.api.v1.services.availability_service.availability_service",
            new=AsyncMock(side_effect=deadlock_exc),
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
    assert resp.json()["detail"] == (
        "This time slot is currently unavailable due to a concurrent update. Please try again."
    )
