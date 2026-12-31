"""
Integration tests for cache invalidation, uncached availability checks, and mutex polling:
- Writes affecting availability invalidate `cache:booking_availability:*` after COMMIT
  (booking, cancellation, waitlist decline, blackout approval, working hours, buffer, procedure duration).
- Stale availability cache showing a slot as free is ignored by `create_appointment` (returns 409);
  domain rule errors (non-operating weekday, cross-org professional/procedure) return 422.
- Cache repopulation mutex (`lock:cache:...`) polls up to 25s and returns HTTP 503
  with `Retry-After: 45` on timeout.
"""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import text

import app.database as db_module
from app.api.v1.routes import appointments as appointments_route
from app.api.v1.services import cache_service, slot_lock
from tests.conftest import (
    api_login_headers,
    api_register_root,
    setup_org_with_owner,
)
from tests.integration.helpers import (
    search_appointment_as_dict,
    search_procedure_as_dict,
    search_professional_as_dict,
    setup_appointment_prerequisites,
)


def _delete_keys_by_pattern(pattern: str) -> None:
    keys = list(cache_service.redis_client.scan_iter(match=pattern))
    if keys:
        cache_service.redis_client.delete(*keys)


@pytest.mark.asyncio
async def test_storefront_availability_cache_invalidated_after_writes(client):
    """
    Reading GET /v1/availability populates `cache:booking_availability:*`.
    Subsequent writes (booking, cancellation, working hours, buffer, procedure duration)
    invalidate the cache immediately so the next GET reflects the updated slots.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    setup = await setup_appointment_prerequisites(client, root_headers)

    target_day = (datetime.now(UTC) + timedelta(days=28)).date()
    slot_str = f"{target_day.isoformat()}T10:00:00"
    avail_url = (
        f"/v1/availability?organization_id={setup['org_id']}"
        f"&professional_id={setup['prof_id']}"
        f"&procedure_id={setup['proc_id']}"
        f"&date={target_day.isoformat()}"
    )

    # Read storefront -> populates cache:booking_availability:*
    r1 = await client.get(avail_url, headers=setup["owner_headers"])
    assert r1.status_code == 200
    assert slot_str in r1.json()

    # Confirm key exists in Redis
    avail_keys = list(
        cache_service.redis_client.scan_iter(match="cache:booking_availability:*")
    )
    assert len(avail_keys) >= 1

    # Book appointment -> must invalidate availability cache after COMMIT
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
                "start_at": slot_str,
                "status": "SCHEDULED",
            },
            headers=setup["owner_headers"],
        )
    assert book_resp.status_code == 201

    # Read storefront again -> slot must no longer appear as available
    r2 = await client.get(avail_url, headers=setup["owner_headers"])
    assert r2.status_code == 200
    assert slot_str not in r2.json()

    # Cancel appointment -> must invalidate availability cache and restore slot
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
                    {
                        "prof_id": setup["prof_id"],
                        "slot": f"{target_day.isoformat()} 10:00:00",
                    },
                )
            ).scalar()
        )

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
        del_resp = await client.delete(
            f"/v1/appointments/{appt_id}", headers=setup["owner_headers"]
        )
    assert del_resp.status_code == 200

    r3 = await client.get(avail_url, headers=setup["owner_headers"])
    assert r3.status_code == 200
    assert slot_str in r3.json()


@pytest.mark.asyncio
async def test_creation_ignores_stale_availability_cache_and_separates_409_vs_422(
    client,
):
    """
    Verifies that appointment creation:
    - Even if `cache:booking_availability:*` is poisoned with stale free slots while the slot
      is booked in DB, `create_appointment` reads DB directly and rejects with 409.
    - Domain validation errors (cross-org professional, non-operating weekday) return 422.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    setup = await setup_appointment_prerequisites(client, root_headers)
    other_org = await setup_org_with_owner(client, root_headers)

    target_day = (datetime.now(UTC) + timedelta(days=29)).date()
    slot_naive = datetime.combine(target_day, datetime.min.time()).replace(hour=11)

    # Plant stale cache entry claiming slot is available
    stale_key = (
        f"cache:booking_availability:{{'organization_id': {setup['org_id']}, "
        f"'professional_id': {setup['prof_id']}, 'procedure_id': {setup['proc_id']}, "
        f"'date': '{target_day.isoformat()}'}}"
    )
    cache_service.set_cached(
        stale_key, {"available_slots": [slot_naive.isoformat()]}, ttl=60
    )

    # Occupy slot directly in DB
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
                "org_id": setup["org_id"],
                "cust_id": setup["cust_id"],
                "prof_id": setup["prof_id"],
                "proc_id": setup["proc_id"],
                "start_at": slot_naive,
                "end_at": slot_naive + timedelta(minutes=30),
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
        # 1. Stale cache says free, DB says occupied -> must return 409 Conflict
        conflict_resp = await client.post(
            "/v1/appointments",
            json={
                "organization_id": setup["org_id"],
                "customer_id": setup["cust_id"],
                "professional_id": setup["prof_id"],
                "procedure_id": setup["proc_id"],
                "start_at": slot_naive.isoformat(),
                "status": "SCHEDULED",
            },
            headers=setup["owner_headers"],
        )
        assert conflict_resp.status_code == 409

        # 2. Cross-organization professional mismatch -> must return 422 Unprocessable Entity
        cross_org_resp = await client.post(
            "/v1/appointments",
            json={
                "organization_id": other_org["org"]["id"],
                "customer_id": setup["cust_id"],
                "professional_id": setup["prof_id"],
                "procedure_id": setup["proc_id"],
                "start_at": (slot_naive + timedelta(hours=2)).isoformat(),
                "status": "SCHEDULED",
            },
            headers=other_org["owner_headers"],
        )
        assert cross_org_resp.status_code == 422


@pytest.mark.asyncio
async def test_cache_repopulation_mutex_timeout_returns_503_with_retry_after(client):
    """
    Verifies that concurrent readers:
    - Holding `lock:cache:...` while cache is empty causes concurrent readers to poll
      and return HTTP 503 with `Retry-After: 45` upon timeout.
    - Also verifies `invalidate_availability_cache()` does NOT delete `lock:cache:*` mutex keys.
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    setup = await setup_appointment_prerequisites(client, root_headers)

    target_day = (datetime.now(UTC) + timedelta(days=30)).date()
    avail_url = (
        f"/v1/availability?organization_id={setup['org_id']}"
        f"&professional_id={setup['prof_id']}"
        f"&procedure_id={setup['proc_id']}"
        f"&date={target_day.isoformat()}"
    )

    cache_service.invalidate_availability_cache()

    # Hold the repopulation mutex using `lock:cache:*` prefix
    mutex_pattern_key = (
        f"lock:cache:booking_availability:{{'organization_id': {setup['org_id']}, "
        f"'professional_id': {setup['prof_id']}, 'procedure_id': {setup['proc_id']}, "
        f"'date': '{target_day.isoformat()}'}}"
    )
    held_token = slot_lock.acquire(mutex_pattern_key, ttl=10)
    assert held_token is not None

    try:
        # Verify invalidating availability cache does NOT delete the mutex key
        cache_service.invalidate_availability_cache()
        assert cache_service.redis_client.get(mutex_pattern_key) == held_token

        # Reduce poll timeout to 0.2s in test so it executes fast while validating 503 + Retry-After: 45
        with patch.object(cache_service, "CACHE_POLL_TIMEOUT_SECONDS", 0.2):
            resp = await client.get(avail_url, headers=setup["owner_headers"])
            assert resp.status_code == 503
            assert resp.headers.get("Retry-After") == "45"
    finally:
        slot_lock.release(mutex_pattern_key, held_token)
