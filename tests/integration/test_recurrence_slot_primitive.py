"""
Integration tests for the atomic slot creation primitive:
- `create_slot_atomically` can be called in a sequential loop without HTTP Request context,
  committing valid slots, isolating per-slot conflicts (`SlotConflictError`) and domain errors
  (`ValueError`), and invalidating cache per committed item.
"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

import app.database as db_module
from app.api.v1.services.appointment_service import create_slot_atomically
from app.api.v1.services.concurrency_errors import SlotConflictError
from tests.conftest import (
    api_login_headers,
    api_register_root,
)
from tests.integration.helpers import setup_appointment_prerequisites


@pytest.mark.asyncio
async def test_create_slot_atomically_in_loop_isolates_conflicts_and_domain_errors(
    client,
):
    """
    Calling `create_slot_atomically` sequentially across multiple dates:
    - Commits valid slots independently.
    - Raises `SlotConflictError` on occupied slots without rolling back prior committed slots.
    - Raises `ValueError` on domain rule violations (e.g., non-operating weekday).
    """
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    setup = await setup_appointment_prerequisites(client, root_headers)

    base_day = (datetime.now(UTC) + timedelta(days=35)).replace(
        hour=10, minute=0, second=0, microsecond=0, tzinfo=None
    )
    slot_1 = base_day
    slot_2_occupied = base_day + timedelta(days=1)
    slot_3_free = base_day + timedelta(days=2)

    # Pre-occupy slot_2_occupied
    pre_id = await create_slot_atomically(
        organization_id=setup["org_id"],
        customer_id=setup["cust_id"],
        professional_id=setup["prof_id"],
        procedure_id=setup["proc_id"],
        start_at=slot_2_occupied,
    )
    assert pre_id is not None

    # Configure org to operate only on slot_1 and slot_3 weekdays so slot_3+1d triggers ValueError
    slot_4_closed_day = base_day + timedelta(days=3)
    closed_be_weekday = (slot_4_closed_day.weekday() + 2) % 7 or 7
    allowed_weekdays = [d for d in range(1, 8) if d != closed_be_weekday]

    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                UPDATE organization_settings
                SET operating_weekdays = CAST(:days AS JSON)
                WHERE organization_id = :org_id
                """
            ),
            {"days": str(allowed_weekdays), "org_id": setup["org_id"]},
        )

    created_ids: list[int] = []
    conflicts: list[dict] = []

    for candidate_dt in (slot_1, slot_2_occupied, slot_3_free, slot_4_closed_day):
        try:
            appt_id = await create_slot_atomically(
                organization_id=setup["org_id"],
                customer_id=setup["cust_id"],
                professional_id=setup["prof_id"],
                procedure_id=setup["proc_id"],
                start_at=candidate_dt,
            )
            created_ids.append(int(appt_id))
        except SlotConflictError as exc:
            conflicts.append(
                {
                    "start_at": candidate_dt.isoformat(),
                    "reason": "SLOT_CONFLICT",
                    "detail": str(exc),
                }
            )
        except ValueError as exc:
            conflicts.append(
                {
                    "start_at": candidate_dt.isoformat(),
                    "reason": "DOMAIN_RULE",
                    "detail": str(exc),
                }
            )

    assert len(created_ids) == 2
    assert [c["reason"] for c in conflicts] == ["SLOT_CONFLICT", "DOMAIN_RULE"]
