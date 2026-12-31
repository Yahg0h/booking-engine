"""
Integration tests for database constraints and transactional outbox schema:
- appointments.active_slot generated STORED column & uq_prof_active_slot
- appointments.rescheduled_from_id self-referencing FK
- outbox_events table structure & sweeper index usage (EXPLAIN)
"""

from datetime import UTC, datetime, timedelta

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


async def _seed_schema_fixtures(client) -> dict:
    root = await api_register_root(client)
    root_headers = await api_login_headers(client, root["email"], root["password"])
    data = await setup_org_with_owner(client, root_headers)
    org_id = data["org"]["id"]

    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO professionals (organization_id, name, buffer_time_minutes, is_active)
                VALUES (:org_id, :name, 0, TRUE)
                """
            ),
            {"org_id": org_id, "name": unique_name("ProfSchema")},
        )
        prof_id = (
            await conn.execute(
                text(
                    "SELECT id FROM professionals WHERE organization_id = :org_id ORDER BY id DESC LIMIT 1"
                ),
                {"org_id": org_id},
            )
        ).scalar()

        await conn.execute(
            text(
                """
                INSERT INTO procedures (organization_id, name, duration_minutes, price, is_active)
                VALUES (:org_id, :name, 30, 100.00, TRUE)
                """
            ),
            {"org_id": org_id, "name": unique_name("ProcSchema")},
        )
        proc_id = (
            await conn.execute(
                text(
                    "SELECT id FROM procedures WHERE organization_id = :org_id ORDER BY id DESC LIMIT 1"
                ),
                {"org_id": org_id},
            )
        ).scalar()

        await conn.execute(
            text(
                """
                INSERT INTO customers (organization_id, name, email, phone, is_active)
                VALUES (:org_id, :name, :email, '+5511999990000', TRUE)
                """
            ),
            {
                "org_id": org_id,
                "name": unique_name("CustSchema"),
                "email": unique_email(),
            },
        )
        cust_id = (
            await conn.execute(
                text(
                    "SELECT id FROM customers WHERE organization_id = :org_id ORDER BY id DESC LIMIT 1"
                ),
                {"org_id": org_id},
            )
        ).scalar()

    return {
        "org_id": org_id,
        "prof_id": prof_id,
        "proc_id": proc_id,
        "cust_id": cust_id,
    }


@pytest.mark.asyncio
async def test_active_slot_generated_column_and_unique_constraint(client):
    """
    Criteria 3.2 & 3.3:
    - Two SCHEDULED appointments for the same professional and start_at must fail (1062).
    - Updating status to CANCELLED or NO_SHOW automatically recomputes active_slot to NULL.
    - Multiple CANCELLED and NO_SHOW rows in the same slot are allowed, and a new SCHEDULED can reuse it.
    """
    seeded = await _seed_schema_fixtures(client)
    slot_start = datetime.now(UTC).replace(
        hour=10, minute=0, second=0, microsecond=0, tzinfo=None
    ) + timedelta(days=7)
    slot_end = slot_start + timedelta(minutes=30)

    insert_sql = text(
        """
        INSERT INTO appointments (
            organization_id, customer_id, professional_id, procedure_id,
            start_at, end_at, status
        )
        VALUES (
            :org_id, :cust_id, :prof_id, :proc_id,
            :start_at, :end_at, :status
        )
        """
    )
    base_params = {
        "org_id": seeded["org_id"],
        "cust_id": seeded["cust_id"],
        "prof_id": seeded["prof_id"],
        "proc_id": seeded["proc_id"],
        "start_at": slot_start,
        "end_at": slot_end,
    }

    # 1. Insert first SCHEDULED appointment -> active_slot equals start_at
    async with db_module.engine.begin() as conn:
        await conn.execute(insert_sql, {**base_params, "status": "SCHEDULED"})
        row = (
            (
                await conn.execute(
                    text(
                        """
                        SELECT id, active_slot FROM appointments
                        WHERE professional_id = :prof_id AND start_at = :start_at
                        ORDER BY id DESC LIMIT 1
                        """
                    ),
                    {"prof_id": seeded["prof_id"], "start_at": slot_start},
                )
            )
            .mappings()
            .one()
        )
        first_id = row["id"]
        assert row["active_slot"] == slot_start

    # 2. Second SCHEDULED in the same slot must raise IntegrityError (1062)
    with pytest.raises(IntegrityError) as exc_info:
        async with db_module.engine.begin() as conn:
            await conn.execute(insert_sql, {**base_params, "status": "SCHEDULED"})
    assert exc_info.value.orig.args[0] == 1062

    # 3. Update first appointment to CANCELLED -> active_slot becomes NULL automatically
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text("UPDATE appointments SET status = 'CANCELLED' WHERE id = :id"),
            {"id": first_id},
        )
        active_val = (
            await conn.execute(
                text("SELECT active_slot FROM appointments WHERE id = :id"),
                {"id": first_id},
            )
        ).scalar()
        assert active_val is None

    # 4. Multiple CANCELLED and NO_SHOW rows in the same slot succeed, plus one new SCHEDULED
    async with db_module.engine.begin() as conn:
        await conn.execute(insert_sql, {**base_params, "status": "CANCELLED"})
        await conn.execute(insert_sql, {**base_params, "status": "NO_SHOW"})
        await conn.execute(insert_sql, {**base_params, "status": "NO_SHOW"})
        await conn.execute(insert_sql, {**base_params, "status": "SCHEDULED"})

        count_total = (
            await conn.execute(
                text(
                    """
                    SELECT COUNT(*) FROM appointments
                    WHERE professional_id = :prof_id AND start_at = :start_at
                    """
                ),
                {"prof_id": seeded["prof_id"], "start_at": slot_start},
            )
        ).scalar()
        assert count_total == 5


@pytest.mark.asyncio
async def test_rescheduled_from_id_foreign_key_constraint(client):
    """
    Verifies that the rescheduled_from_id foreign key:
    - rescheduled_from_id accepts NULL and valid appointment IDs.
    - rescheduled_from_id rejects non-existent appointment IDs (FK error 1452).
    """
    seeded = await _seed_schema_fixtures(client)
    slot_start = datetime.now(UTC).replace(
        hour=11, minute=0, second=0, microsecond=0, tzinfo=None
    ) + timedelta(days=8)
    slot_end = slot_start + timedelta(minutes=30)

    # 1. Insert with rescheduled_from_id = NULL succeeds
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO appointments (
                    organization_id, customer_id, professional_id, procedure_id,
                    start_at, end_at, status, rescheduled_from_id
                )
                VALUES (
                    :org_id, :cust_id, :prof_id, :proc_id,
                    :start_at, :end_at, 'CANCELLED', NULL
                )
                """
            ),
            {
                "org_id": seeded["org_id"],
                "cust_id": seeded["cust_id"],
                "prof_id": seeded["prof_id"],
                "proc_id": seeded["proc_id"],
                "start_at": slot_start,
                "end_at": slot_end,
            },
        )
        valid_parent_id = (await conn.execute(text("SELECT LAST_INSERT_ID()"))).scalar()

    # 2. Insert with non-existent rescheduled_from_id fails with FK violation (1452)
    with pytest.raises(IntegrityError) as exc_info:
        async with db_module.engine.begin() as conn:
            await conn.execute(
                text(
                    """
                    INSERT INTO appointments (
                        organization_id, customer_id, professional_id, procedure_id,
                        start_at, end_at, status, rescheduled_from_id
                    )
                    VALUES (
                        :org_id, :cust_id, :prof_id, :proc_id,
                        :start_at, :end_at, 'SCHEDULED', 999999999
                    )
                    """
                ),
                {
                    "org_id": seeded["org_id"],
                    "cust_id": seeded["cust_id"],
                    "prof_id": seeded["prof_id"],
                    "proc_id": seeded["proc_id"],
                    "start_at": slot_start + timedelta(hours=1),
                    "end_at": slot_end + timedelta(hours=1),
                },
            )
    assert exc_info.value.orig.args[0] == 1452

    # 3. Insert with valid rescheduled_from_id succeeds
    async with db_module.engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO appointments (
                    organization_id, customer_id, professional_id, procedure_id,
                    start_at, end_at, status, rescheduled_from_id
                )
                VALUES (
                    :org_id, :cust_id, :prof_id, :proc_id,
                    :start_at, :end_at, 'SCHEDULED', :parent_id
                )
                """
            ),
            {
                "org_id": seeded["org_id"],
                "cust_id": seeded["cust_id"],
                "prof_id": seeded["prof_id"],
                "proc_id": seeded["proc_id"],
                "start_at": slot_start + timedelta(hours=1),
                "end_at": slot_end + timedelta(hours=1),
                "parent_id": valid_parent_id,
            },
        )


@pytest.mark.asyncio
async def test_outbox_events_table_and_sweeper_indexes(client):
    """
    - Verifies outbox_events columns, default values, and that EXPLAIN for both
      sweeper queries uses their exact dedicated composite indexes.
    """
    inserted_ids: list[int] = []
    try:
        async with db_module.engine.begin() as conn:
            # Seed 30 rows so InnoDB index selectivity clearly differentiates
            # next_attempt_at vs updated_at range scans
            for idx in range(30):
                status_val = "PENDING" if idx % 2 == 0 else "PROCESSING"
                age_seconds = 10 if idx < 15 else 300
                await conn.execute(
                    text(
                        """
                        INSERT INTO outbox_events (
                            event_type, aggregate_id, payload, status, next_attempt_at, updated_at
                        )
                        VALUES (
                            'APPOINTMENT_CANCELLED',
                            :agg_id,
                            CAST('{"appointment_id": 123}' AS JSON),
                            :status,
                            NOW() - INTERVAL :age SECOND,
                            NOW() - INTERVAL :age SECOND
                        )
                        """
                    ),
                    {
                        "agg_id": 1000 + idx,
                        "status": status_val,
                        "age": age_seconds,
                    },
                )
                row_id = (await conn.execute(text("SELECT LAST_INSERT_ID()"))).scalar()
                inserted_ids.append(row_id)

            # Verify defaults on the first PENDING row
            pending_row = (
                (
                    await conn.execute(
                        text("SELECT * FROM outbox_events WHERE id = :id"),
                        {"id": inserted_ids[0]},
                    )
                )
                .mappings()
                .one()
            )

            assert pending_row["status"] == "PENDING"
            assert pending_row["retry_count"] == 0
            assert pending_row["created_at"] is not None
            assert pending_row["next_attempt_at"] is not None
            assert pending_row["updated_at"] is not None
            assert pending_row["processed_at"] is None

        # Refresh InnoDB index statistics outside transaction before running EXPLAIN
        async with db_module.engine.connect() as conn:
            await conn.execute(text("ANALYZE TABLE outbox_events"))

            # Verify EXPLAIN uses exact index for PENDING sweeper query
            explain_pending = (
                (
                    await conn.execute(
                        text(
                            """
                        EXPLAIN SELECT id FROM outbox_events
                        WHERE status = 'PENDING'
                          AND next_attempt_at <= NOW() - INTERVAL 25 SECOND
                        """
                        )
                    )
                )
                .mappings()
                .all()
            )
            assert explain_pending[0]["key"] == "idx_outbox_status_next_attempt"

            # Verify EXPLAIN uses exact index for PROCESSING sweeper query
            explain_processing = (
                (
                    await conn.execute(
                        text(
                            """
                        EXPLAIN SELECT id FROM outbox_events
                        WHERE status = 'PROCESSING'
                          AND updated_at < NOW() - INTERVAL 120 SECOND
                        """
                        )
                    )
                )
                .mappings()
                .all()
            )
            assert explain_processing[0]["key"] == "idx_outbox_status_updated"
    finally:
        if inserted_ids:
            async with db_module.engine.begin() as conn:
                await conn.execute(
                    text(
                        f"DELETE FROM outbox_events WHERE id IN ({','.join(map(str, inserted_ids))})"
                    )
                )
