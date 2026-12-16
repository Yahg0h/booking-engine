from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.api.v1.services.waitlist_rules import (
    WaitlistRuleError,
    build_new_waitlist_entry,
    resolve_slot_status,
)
from app.database import engine


async def create_waitlist_entry(
    *,
    org_id: int,
    professional_id: int,
    start_at: datetime,
    customer_id: int,
    now: datetime | None = None,
) -> dict:
    """
    Reads current slot facts, validates domain rules, and inserts a new
    waitlist entry inside a single transaction.
    """
    current_time = now or datetime.now(UTC).replace(tzinfo=None)

    try:
        async with engine.begin() as conn:
            # Check if professional's schedule is cancelled and or blocked for this slot
            blackout_res = await conn.execute(
                text(
                    """
                    SELECT 1 FROM blackouts
                    WHERE professional_id = :professional_id
                      AND status = 'ACCEPTED'
                      AND start_at <= :start_at
                      AND end_at > :start_at
                    LIMIT 1
                    """
                ),
                {"professional_id": professional_id, "start_at": start_at},
            )
            schedule_cancelled = blackout_res.first() is not None

            # Check existing appointments in this slot (ignoring CANCELLED)
            appt_res = await conn.execute(
                text(
                    """
                    SELECT customer_id FROM appointments
                    WHERE organization_id = :org_id
                      AND professional_id = :professional_id
                      AND start_at = :start_at
                      AND status != 'CANCELLED'
                    """
                ),
                {
                    "org_id": org_id,
                    "professional_id": professional_id,
                    "start_at": start_at,
                },
            )
            active_appointments = appt_res.mappings().all()
            has_any_appointment = len(active_appointments) > 0
            customer_has_active_appointment = any(
                row["customer_id"] == customer_id for row in active_appointments
            )

            # Read all waitlist entries for this slot
            entries_res = await conn.execute(
                text(
                    """
                    SELECT * FROM waitlist_entries
                    WHERE org_id = :org_id
                      AND professional_id = :professional_id
                      AND start_at = :start_at
                    """
                ),
                {
                    "org_id": org_id,
                    "professional_id": professional_id,
                    "start_at": start_at,
                },
            )
            slot_entries = entries_res.mappings().all()
            customer_entries_in_slot = [
                row for row in slot_entries if row["customer_id"] == customer_id
            ]

            slot_status = resolve_slot_status(
                slot_entries,
                has_appointment=has_any_appointment,
                schedule_cancelled=schedule_cancelled,
            )

            new_entry_payload = build_new_waitlist_entry(
                org_id=org_id,
                professional_id=professional_id,
                start_at=start_at,
                customer_id=customer_id,
                slot_status=slot_status,
                customer_has_active_appointment=customer_has_active_appointment,
                customer_entries_in_slot=customer_entries_in_slot,
                now=current_time,
            )

            await conn.execute(
                text(
                    """
                    INSERT INTO waitlist_entries (
                        org_id, professional_id, start_at, customer_id,
                        status, joined_at, expires_at, viewed_at,
                        attempts, unseen_expirations, next_offer_at,
                        notified_at, exit_reason
                    )
                    VALUES (
                        :org_id, :professional_id, :start_at, :customer_id,
                        :status, :joined_at, :expires_at, :viewed_at,
                        :attempts, :unseen_expirations, :next_offer_at,
                        :notified_at, :exit_reason
                    )
                    """
                ),
                new_entry_payload,
            )


            created_res = await conn.execute(
                text(
                    """
                    SELECT * FROM waitlist_entries
                    WHERE org_id = :org_id
                      AND professional_id = :professional_id
                      AND start_at = :start_at
                      AND customer_id = :customer_id
                    ORDER BY id DESC LIMIT 1
                    """
                ),
                {
                    "org_id": org_id,
                    "professional_id": professional_id,
                    "start_at": start_at,
                    "customer_id": customer_id,
                },
            )
            return dict(created_res.mappings().one())

    except IntegrityError as exc:
        orig_args = getattr(exc.orig, "args", ())
        error_code = orig_args[0] if orig_args else None
        if error_code == 1062 and "uq_waitlist_active_customer_slot" in str(exc.orig):
            raise WaitlistRuleError(
                "DUPLICATE_ACTIVE_ENTRY",
                "Customer already has an active entry for this time slot.",
            ) from exc
        raise
