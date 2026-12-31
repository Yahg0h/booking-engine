"""
Unit tests for appointment_service.py

All DB interactions are mocked via AsyncMock on engine.begin() / engine.connect().
Focus: distributed locks, availability checks, dynamic query building, access checks.
"""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.api.v1.services.appointment_service import (
    appointment_canceled,
    appointment_completed,
    check_appointment_access,
    create_appointment,
    list_appointments_by_time_frame,
    list_appointments_filtered,
    search_appointment_by_id,
    update_appointments,
)

# ==========================================
# HELPERS
# ==========================================


def make_fake_appointment(overrides: dict = {}) -> dict:
    now = datetime.now()
    base = {
        "id": 1,
        "organization_id": 10,
        "customer_id": 1,
        "professional_id": 1,
        "procedure_id": 1,
        "start_at": now,
        "end_at": now + timedelta(minutes=30),
        "status": "SCHEDULED",
        "notes": "Initial appointment",
    }
    return {**base, **overrides}


def _make_conn(scalar_val=None, mapping_val=None, all_val=None) -> AsyncMock:
    mock_result = MagicMock()
    mock_result.scalar.return_value = scalar_val
    mock_result.mappings.return_value.one_or_none.return_value = mapping_val
    mock_result.mappings.return_value.all.return_value = all_val or []

    mock_conn = AsyncMock()
    mock_conn.execute = AsyncMock(return_value=mock_result)
    mock_conn.__aenter__ = AsyncMock(return_value=mock_conn)
    mock_conn.__aexit__ = AsyncMock(return_value=False)
    return mock_conn


# ==========================================
# create_appointment
# ==========================================


@pytest.mark.asyncio
async def test_create_appointment_lock_failed_raises_value_error():
    """If distributed lock cannot be acquired, raise ValueError."""
    now = datetime.now()

    with (
        patch(
            "app.api.v1.services.appointment_service.acquire_slot_lock",
            return_value=None,
        ),
        patch("app.api.v1.services.appointment_service.engine"),
    ):
        with pytest.raises(ValueError, match="Slot no longer available"):
            await create_appointment(
                organization_id=10,
                customer_id=1,
                professional_id=1,
                procedure_id=1,
                start_at=now,
                status="SCHEDULED",
            )


@pytest.mark.asyncio
async def test_create_appointment_slot_unavailable_raises_value_error():
    """If requested start_at is not in available_slots, raise ValueError."""
    now = datetime.now()
    mock_conn = _make_conn(all_val=[])

    with (
        patch(
            "app.api.v1.services.appointment_service.acquire_slot_lock",
            return_value="fake-uuid-token",
        ) as mock_acq,
        patch("app.api.v1.services.appointment_service.release_slot_lock") as mock_rel,
        patch(
            "app.api.v1.services.availability_service.availability_service",
            new=AsyncMock(return_value=[]),
        ),
        patch("app.api.v1.services.appointment_service.engine") as mock_engine,
    ):
        mock_engine.begin.return_value = mock_conn

        with pytest.raises(ValueError, match="Selected time is not available"):
            await create_appointment(
                organization_id=10,
                customer_id=1,
                professional_id=1,
                procedure_id=1,
                start_at=now,
                status="SCHEDULED",
            )

    mock_rel.assert_called_once_with(mock_acq.call_args[0][0], "fake-uuid-token")


@pytest.mark.asyncio
async def test_create_appointment_success():
    """When lock is acquired and slot is available, appointment is created."""
    now = datetime.now()
    fake_procedure = {"id": 1, "duration_minutes": 30}
    mock_conn = _make_conn(scalar_val=77)

    with (
        patch(
            "app.api.v1.services.appointment_service.acquire_slot_lock",
            return_value="fake-uuid-token",
        ) as mock_acq,
        patch("app.api.v1.services.appointment_service.release_slot_lock") as mock_rel,
        patch(
            "app.api.v1.services.availability_service.availability_service",
            new=AsyncMock(return_value=[now]),
        ),
        patch(
            "app.api.v1.services.appointment_service.search_procedure_by_id",
            new=AsyncMock(return_value=fake_procedure),
        ),
        patch("app.api.v1.services.appointment_service.engine") as mock_engine,
    ):
        mock_engine.begin.return_value = mock_conn

        result = await create_appointment(
            organization_id=10,
            customer_id=1,
            professional_id=1,
            procedure_id=1,
            start_at=now,
            status="SCHEDULED",
        )

    assert result == 77
    mock_rel.assert_called_once_with(mock_acq.call_args[0][0], "fake-uuid-token")


@pytest.mark.asyncio
async def test_create_appointment_execution_order():
    """
    Verifies exact execution sequence:
    1. Acquire Redis slot lock (outside DB transaction)
    2. Open DB transaction (`engine.begin`)
    3. Lock professional row (`lock_professionals`)
    4. Check waitlist offer/queue (`resolve_slot_status`)
    5. Check availability & INSERT appointment
    6. COMMIT transaction
    7. Release Redis lock in `finally`
    8. Invalidate cache after COMMIT
    """
    events: list[str] = []
    target_start = datetime(2026, 12, 28, 10, 0, 0)
    fake_procedure = {"id": 1, "duration_minutes": 30}

    def fake_acquire(key, ttl=8):
        events.append("1_redis_acquire")
        return "token-123"

    def fake_release(key, token):
        events.append("7_redis_release")
        return True

    async def fake_lock_profs(conn, ids):
        events.append("3_db_lock_professionals")
        return ids

    async def fake_availability(*args, **kwargs):
        events.append("4b_check_availability")
        return [target_start]

    def fake_invalidate():
        events.append("8_invalidate_cache")
        return 1

    mock_result = MagicMock()
    mock_result.scalar.return_value = 99
    mock_result.mappings.return_value.all.return_value = []

    mock_conn = AsyncMock()

    async def fake_execute(stmt, params=None):
        sql_str = str(stmt)
        if "FROM waitlist_entries" in sql_str:
            events.append("4a_check_waitlist")
        elif "INSERT INTO appointments" in sql_str:
            events.append("5_db_insert")
        return mock_result

    mock_conn.execute = AsyncMock(side_effect=fake_execute)

    class FakeBeginCtx:
        async def __aenter__(self):
            events.append("2_tx_begin")
            return mock_conn

        async def __aexit__(self, exc_type, exc, tb):
            if exc_type is None:
                events.append("6_tx_commit")
            return False

    with (
        patch(
            "app.api.v1.services.appointment_service.acquire_slot_lock",
            side_effect=fake_acquire,
        ),
        patch(
            "app.api.v1.services.appointment_service.release_slot_lock",
            side_effect=fake_release,
        ),
        patch(
            "app.api.v1.services.appointment_service.lock_professionals",
            side_effect=fake_lock_profs,
        ),
        patch(
            "app.api.v1.services.availability_service.availability_service",
            side_effect=fake_availability,
        ),
        patch(
            "app.api.v1.services.appointment_service.search_procedure_by_id",
            new=AsyncMock(return_value=fake_procedure),
        ),
        patch(
            "app.api.v1.services.appointment_service.invalidate_availability_cache",
            side_effect=fake_invalidate,
        ),
        patch("app.api.v1.services.appointment_service.engine") as mock_engine,
    ):
        mock_engine.begin.return_value = FakeBeginCtx()

        appt_id = await create_appointment(
            organization_id=10,
            customer_id=1,
            professional_id=5,
            procedure_id=1,
            start_at=target_start,
            status="SCHEDULED",
        )

    assert appt_id == 99
    assert events == [
        "1_redis_acquire",
        "2_tx_begin",
        "3_db_lock_professionals",
        "4a_check_waitlist",
        "4b_check_availability",
        "5_db_insert",
        "6_tx_commit",
        "7_redis_release",
        "8_invalidate_cache",
    ]


# ==========================================
# search_appointment_by_id
# ==========================================


@pytest.mark.asyncio
async def test_search_appointment_by_id_found():
    fake_app = make_fake_appointment()
    mock_conn = _make_conn(mapping_val=fake_app)

    with patch("app.api.v1.services.appointment_service.engine") as mock_engine:
        mock_engine.connect.return_value = mock_conn

        result = await search_appointment_by_id(1)

    assert result == fake_app


@pytest.mark.asyncio
async def test_search_appointment_by_id_not_found():
    mock_conn = _make_conn(mapping_val=None)

    with patch("app.api.v1.services.appointment_service.engine") as mock_engine:
        mock_engine.connect.return_value = mock_conn

        result = await search_appointment_by_id(9999)

    assert result is None


# ==========================================
# list_appointments_filtered
# ==========================================


@pytest.mark.asyncio
async def test_list_appointments_filtered_returns_list():
    rows = [make_fake_appointment()]
    mock_conn = _make_conn(all_val=rows)

    with patch("app.api.v1.services.appointment_service.engine") as mock_engine:
        mock_engine.connect.return_value = mock_conn

        result = await list_appointments_filtered(
            organization_id=10,
            customer_id=None,
            professional_id=None,
            procedure_id=None,
            start_at=None,
            end_at=None,
            status=None,
        )

    assert isinstance(result, list)
    assert len(result) == 1


# ==========================================
# list_appointments_by_time_frame
# ==========================================


@pytest.mark.asyncio
async def test_list_appointments_by_time_frame_returns_list():
    now = datetime.now()
    rows = [{"id": 1, "start_at": now, "end_at": now + timedelta(minutes=30)}]
    mock_conn = _make_conn(all_val=rows)

    with patch("app.api.v1.services.appointment_service.engine") as mock_engine:
        mock_engine.connect.return_value = mock_conn

        result = await list_appointments_by_time_frame(
            organization_id=10,
            professional_id=1,
            start_at=now,
            end_at=now + timedelta(days=1),
        )

    assert isinstance(result, list)
    assert len(result) == 1


# ==========================================
# update_appointments
# ==========================================


@pytest.mark.asyncio
async def test_update_appointments_no_fields_returns_none():
    fake_app = make_fake_appointment()
    mock_conn = _make_conn(mapping_val=fake_app)

    with (
        patch(
            "app.api.v1.services.appointment_service.search_appointment_by_id",
            new=AsyncMock(return_value=fake_app),
        ),
        patch(
            "app.api.v1.services.appointment_service.acquire_slot_lock",
            return_value="fake-token",
        ),
        patch("app.api.v1.services.appointment_service.release_slot_lock"),
        patch("app.api.v1.services.appointment_service.engine") as mock_engine,
    ):
        mock_engine.begin.return_value = mock_conn

        result = await update_appointments(
            id=1,
            organization_id=10,
            customer_id=1,
            professional_id=1,
            procedure_id=1,
            start_at=None,
            end_at=None,
            status=None,
            notes=None,
        )

    assert result is None


@pytest.mark.asyncio
async def test_update_appointments_status_only_success():
    initial_app = make_fake_appointment({"status": "SCHEDULED"})
    updated_app = make_fake_appointment({"status": "COMPLETED"})

    mock_select_result = MagicMock()
    mock_select_result.mappings.return_value.one_or_none.side_effect = [
        initial_app,
        updated_app,
    ]

    mock_conn = AsyncMock()
    mock_conn.execute = AsyncMock(return_value=mock_select_result)
    mock_conn.__aenter__ = AsyncMock(return_value=mock_conn)
    mock_conn.__aexit__ = AsyncMock(return_value=False)

    with (
        patch(
            "app.api.v1.services.appointment_service.search_appointment_by_id",
            new=AsyncMock(return_value=initial_app),
        ),
        patch(
            "app.api.v1.services.appointment_service.acquire_slot_lock",
            return_value="fake-token",
        ),
        patch("app.api.v1.services.appointment_service.release_slot_lock"),
        patch("app.api.v1.services.appointment_service.invalidate_availability_cache"),
        patch("app.api.v1.services.appointment_service.engine") as mock_engine,
    ):
        mock_engine.begin.return_value = mock_conn

        result = await update_appointments(
            id=1,
            organization_id=10,
            customer_id=1,
            professional_id=1,
            procedure_id=1,
            start_at=None,
            end_at=None,
            status="COMPLETED",
            notes=None,
        )

    assert result["status"] == "COMPLETED"


# ==========================================
# appointment_completed / appointment_canceled
# ==========================================


@pytest.mark.asyncio
async def test_appointment_completed_returns_true():
    fake_app = make_fake_appointment({"status": "SCHEDULED"})
    mock_conn = _make_conn(mapping_val=fake_app)

    with (
        patch(
            "app.api.v1.services.appointment_service.search_appointment_by_id",
            new=AsyncMock(return_value=fake_app),
        ),
        patch(
            "app.api.v1.services.appointment_service.acquire_slot_lock",
            return_value="fake-token",
        ),
        patch("app.api.v1.services.appointment_service.release_slot_lock"),
        patch("app.api.v1.services.appointment_service.invalidate_availability_cache"),
        patch("app.api.v1.services.appointment_service.engine") as mock_engine,
    ):
        mock_engine.begin.return_value = mock_conn

        result = await appointment_completed(1)

    assert result is True


@pytest.mark.asyncio
async def test_appointment_canceled_returns_true():
    fake_app = make_fake_appointment({"status": "SCHEDULED"})
    mock_conn = _make_conn(scalar_val=1, mapping_val=fake_app)

    with (
        patch(
            "app.api.v1.services.appointment_service.search_appointment_by_id",
            new=AsyncMock(return_value=fake_app),
        ),
        patch(
            "app.api.v1.services.appointment_service.acquire_slot_lock",
            return_value="fake-token",
        ),
        patch("app.api.v1.services.appointment_service.release_slot_lock"),
        patch("app.api.v1.services.appointment_service.invalidate_availability_cache"),
        patch("app.api.v1.services.appointment_service.dispatch_outbox_event"),
        patch("app.api.v1.services.appointment_service.engine") as mock_engine,
    ):
        mock_engine.begin.return_value = mock_conn

        result = await appointment_canceled(1)

    assert result is True


# ==========================================
# check_appointment_access
# ==========================================


@pytest.mark.asyncio
async def test_check_appointment_access_root_returns_true():
    fake_user = {"id": 1, "organization_id": None, "role": "ROOT"}

    with (
        patch(
            "app.api.v1.services.appointment_service.search_user_by_id",
            new=AsyncMock(return_value=fake_user),
        ),
        patch(
            "app.api.v1.services.appointment_service.search_professional_by_user_id",
            new=AsyncMock(return_value=None),
        ),
    ):
        result = await check_appointment_access(user_id=1, organization_id=10)

    assert result is True


@pytest.mark.asyncio
async def test_check_appointment_access_owner_same_org_returns_true():
    fake_user = {"id": 2, "organization_id": 10, "role": "OWNER"}

    with (
        patch(
            "app.api.v1.services.appointment_service.search_user_by_id",
            new=AsyncMock(return_value=fake_user),
        ),
        patch(
            "app.api.v1.services.appointment_service.search_professional_by_user_id",
            new=AsyncMock(return_value=None),
        ),
    ):
        result = await check_appointment_access(user_id=2, organization_id=10)

    assert result is True
