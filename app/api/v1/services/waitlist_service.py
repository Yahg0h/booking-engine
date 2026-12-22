import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import bindparam, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.api.v1.services.audit_service import log_action_with_conn
from app.api.v1.services.waitlist_rules import (
    NOTIFIABLE_EXIT_REASONS,
    WaitlistRuleError,
    build_new_waitlist_entry,
    build_waitlist_entry_removal,
    build_waitlist_offer,
    compute_offer_seconds_remaining,
    compute_queue_positions,
    resolve_offer_expiration,
    resolve_slot_status,
    select_next_eligible_entry,
    validate_offer_confirmation,
    validate_waitlist_notice_mark,
)
from app.database import engine

logger = logging.getLogger(__name__)

async def _fetch_slot_facts(
    conn: AsyncConnection,
    *,
    org_id: int,
    professional_id: int,
    start_at: datetime,
    for_update: bool = False,
) -> tuple[bool, list[dict], list[dict]]:
    """
    Shared helper that reads schedule blackout status, active appointments,
    and waitlist entries for a single slot within `conn`.
    """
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
    active_appointments = [dict(row) for row in appt_res.mappings().all()]

    lock_clause = " FOR UPDATE" if for_update else ""
    entries_res = await conn.execute(
        text(
            f"""
            SELECT * FROM waitlist_entries
            WHERE org_id = :org_id
              AND professional_id = :professional_id
              AND start_at = :start_at
            ORDER BY joined_at ASC, id ASC{lock_clause}
            """
        ),
        {
            "org_id": org_id,
            "professional_id": professional_id,
            "start_at": start_at,
        },
    )
    slot_entries = [dict(row) for row in entries_res.mappings().all()]

    return schedule_cancelled, active_appointments, slot_entries

async def lock_professional(conn: AsyncConnection, professional_id: int) -> None:
    """
    Serializes slot state transitions per professional (locking parent row first
    to prevent phantom reads between waitlist entry creation and cancellation
    without risking deadlocks).
    """
    await conn.execute(
        text("SELECT id FROM professionals WHERE id = :professional_id FOR UPDATE"),
        {"professional_id": professional_id},
    )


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
            await lock_professional(conn, professional_id)
            schedule_cancelled, active_appointments, slot_entries = await _fetch_slot_facts(
                conn,
                org_id=org_id,
                professional_id=professional_id,
                start_at=start_at,
                for_update=False,
            )
            has_any_appointment = len(active_appointments) > 0
            customer_has_active_appointment = any(
                row["customer_id"] == customer_id for row in active_appointments
            )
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


async def remove_waitlist_entry(
    *,
    entry_id: int,
    org_id: int,
) -> dict | None:
    """
    Manually removes an IN_QUEUE waitlist entry for an organization.

    Uses a conditional UPDATE on status = 'IN_QUEUE' for concurrency safety:
    - Returns None if the entry does not exist or belongs to another organization (route -> 404).
    - Raises WaitlistRuleError('ENTRY_CURRENTLY_OFFERED') if status == 'OFFERED' (route -> 422).
    - Raises WaitlistRuleError('ENTRY_NOT_IN_QUEUE') if status is terminal (route -> 409).
    - Returns the updated entry dict on success.
    """
    async with engine.begin() as conn:
        # First check existence & tenant ownership (cross-tenant returns None -> 404)
        existing_res = await conn.execute(
            text("SELECT * FROM waitlist_entries WHERE id = :id AND org_id = :org_id"),
            {"id": entry_id, "org_id": org_id},
        )
        existing = existing_res.mappings().one_or_none()
        if existing is None:
            return None

        # Validate pure domain rule before attempting conditional update
        removal_fields = build_waitlist_entry_removal(dict(existing))

        update_res = await conn.execute(
            text(
                """
                UPDATE waitlist_entries
                SET status = :status,
                    exit_reason = :exit_reason,
                    expires_at = :expires_at,
                    next_offer_at = :next_offer_at
                WHERE id = :id
                  AND org_id = :org_id
                  AND status = 'IN_QUEUE'
                """
            ),
            {
                "id": entry_id,
                "org_id": org_id,
                **removal_fields,
            },
        )

        # Concurrency guard: another transaction transitioned the row right before the UPDATE
        if update_res.rowcount == 0:
            recheck_res = await conn.execute(
                text("SELECT * FROM waitlist_entries WHERE id = :id AND org_id = :org_id"),
                {"id": entry_id, "org_id": org_id},
            )
            current = recheck_res.mappings().one_or_none()
            if current is None:
                return None
            # Raises WaitlistRuleError if status became OFFERED (422) or terminal (409)
            build_waitlist_entry_removal(dict(current))
            raise WaitlistRuleError(
                "ENTRY_NOT_IN_QUEUE",
                "The entry could not be removed due to a concurrent change.",
            )

        updated_res = await conn.execute(
            text("SELECT * FROM waitlist_entries WHERE id = :id"),
            {"id": entry_id},
        )
        return dict(updated_res.mappings().one())


async def offer_next_eligible_for_slot(
    *,
    org_id: int,
    professional_id: int,
    start_at: datetime,
    offer_minutes: int,
    now: datetime,
    conn: AsyncConnection,
) -> dict | None:
    """
    Checks if a slot is free of active appointments/blackouts and offers it
    to the next eligible IN_QUEUE entry inside the caller's transaction (`conn`),
    locking slot rows with FOR UPDATE and guarding with rowcount.
    """
    await lock_professional(conn, professional_id)
    schedule_cancelled, active_appointments, slot_entries = await _fetch_slot_facts(
        conn,
        org_id=org_id,
        professional_id=professional_id,
        start_at=start_at,
        for_update=True,
    )

    if schedule_cancelled or len(active_appointments) > 0:
        return None

    next_entry = select_next_eligible_entry(slot_entries, now)
    if next_entry is None:
        return None

    offer_fields = build_waitlist_offer(
        next_entry,
        offer_minutes=offer_minutes,
        now=now,
    )

    update_res = await conn.execute(
        text(
            """
            UPDATE waitlist_entries
            SET status = :status,
                expires_at = :expires_at,
                viewed_at = :viewed_at
            WHERE id = :id
              AND org_id = :org_id
              AND status = 'IN_QUEUE'
            """
        ),
        {
            "id": next_entry["id"],
            "org_id": org_id,
            **offer_fields,
        },
    )
    if update_res.rowcount == 0:
        return None

    updated_res = await conn.execute(
        text("SELECT * FROM waitlist_entries WHERE id = :id AND org_id = :org_id"),
        {"id": next_entry["id"], "org_id": org_id},
    )
    return dict(updated_res.mappings().one())

async def mark_waitlist_offer_opened(
    *,
    entry_id: int,
    org_id: int,
    now: datetime | None = None,
) -> dict | None:
    """
    Records `viewed_at` on the first open of an OFFERED waitlist entry.

    - Returns None if the entry does not exist or belongs to another organization (route -> 404).
    - Raises WaitlistRuleError('ENTRY_NOT_OFFERED') if status != 'OFFERED' (route -> 409).
    - Sets `viewed_at = now` only when `viewed_at IS NULL`; subsequent calls preserve
      the original timestamp and return the current row.
    """
    current_time = now or datetime.now(UTC).replace(tzinfo=None)

    async with engine.begin() as conn:
        existing_res = await conn.execute(
            text("SELECT * FROM waitlist_entries WHERE id = :id AND org_id = :org_id"),
            {"id": entry_id, "org_id": org_id},
        )
        existing = existing_res.mappings().one_or_none()
        if existing is None:
            return None

        if existing["status"] != "OFFERED":
            raise WaitlistRuleError(
                "ENTRY_NOT_OFFERED",
                "Only entries with an active offer (OFFERED) can be opened.",
            )

        if existing["expires_at"] is not None and existing["expires_at"] <= current_time:
         raise WaitlistRuleError(
            "OFFER_EXPIRED",
            "This offer has already expired and can no longer be opened.",
         )

        await conn.execute(
            text(
                """
                UPDATE waitlist_entries
                SET viewed_at = :now
                WHERE id = :id
                AND org_id = :org_id
                AND status = 'OFFERED'
                AND viewed_at IS NULL
                AND expires_at > :now
                """
            ),
            {
                "id": entry_id,
                "org_id": org_id,
                "now": current_time,
            },
        )

        updated_res = await conn.execute(
            text("SELECT * FROM waitlist_entries WHERE id = :id AND org_id = :org_id"),
            {"id": entry_id, "org_id": org_id},
        )
        current = updated_res.mappings().one()
        if current["status"] != "OFFERED":
            raise WaitlistRuleError(
                "ENTRY_NOT_OFFERED",
                "The offer is no longer active.",
            )

        return dict(current)

async def decline_waitlist_offer(
    *,
    entry_id: int,
    org_id: int,
    now: datetime | None = None,
) -> tuple[dict, dict | None] | None:
    """
    Declines an active OFFERED waitlist entry on behalf of the customer.

    Within a single atomic transaction:
    1. Locks the professional row first to maintain deadlock-free lock ordering.
    2. Validates status == 'OFFERED' and expires_at > now (raises 409 errors otherwise).
    3. Applies `resolve_offer_expiration(..., was_viewed=True)` to increment `attempts`
       and either return the entry to IN_QUEUE (with cooldown) or cancel it (MAX_ATTEMPTS_REACHED).
    4. Immediately offers the freed slot to the next eligible IN_QUEUE entry if any.

    Returns (declined_entry, next_offered_entry_or_none), or None if not found / wrong org.
    """
    current_time = now or datetime.now(UTC).replace(tzinfo=None)

    async with engine.begin() as conn:
        # Initial lookup to get professional_id before locking parent row
        lookup_res = await conn.execute(
            text(
                """
                SELECT professional_id FROM waitlist_entries
                WHERE id = :id AND org_id = :org_id
                """
            ),
            {"id": entry_id, "org_id": org_id},
        )
        lookup_row = lookup_res.mappings().one_or_none()
        if lookup_row is None:
            return None

        professional_id = int(lookup_row["professional_id"])
        await lock_professional(conn, professional_id)

        # Re-read entry with FOR UPDATE after acquiring professional lock
        entry_res = await conn.execute(
            text(
                """
                SELECT * FROM waitlist_entries
                WHERE id = :id AND org_id = :org_id
                FOR UPDATE
                """
            ),
            {"id": entry_id, "org_id": org_id},
        )
        entry_row = entry_res.mappings().one_or_none()
        if entry_row is None:
            return None

        entry = dict(entry_row)

        if entry["status"] != "OFFERED":
            raise WaitlistRuleError(
                "ENTRY_NOT_OFFERED",
                "Only entries with an active offer (OFFERED) can be declined.",
            )

        if entry["expires_at"] is not None and entry["expires_at"] <= current_time:
            raise WaitlistRuleError(
                "OFFER_EXPIRED",
                "This offer has already expired and can no longer be accepted.",
            )

        settings_res = await conn.execute(
            text(
                """
                SELECT waitlist_max_attempts, waitlist_offer_minutes, waitlist_cooldown_minutes
                FROM organization_settings
                WHERE organization_id = :org_id
                """
            ),
            {"org_id": org_id},
        )
        org_settings = settings_res.mappings().one()

        resolution = resolve_offer_expiration(
            entry,
            was_viewed=True,
            max_attempts=int(org_settings["waitlist_max_attempts"]),
            cooldown_minutes=int(org_settings["waitlist_cooldown_minutes"]),
            now=current_time,
        )

        update_res = await conn.execute(
            text(
                """
                UPDATE waitlist_entries
                SET status = :status,
                    attempts = :attempts,
                    unseen_expirations = :unseen_expirations,
                    exit_reason = :exit_reason,
                    joined_at = :joined_at,
                    expires_at = :expires_at,
                    next_offer_at = :next_offer_at,
                    viewed_at = :viewed_at
                WHERE id = :id
                  AND org_id = :org_id
                  AND status = 'OFFERED'
                """
            ),
            {
                "id": entry_id,
                "org_id": org_id,
                **resolution,
            },
        )
        if update_res.rowcount == 0:
            raise WaitlistRuleError(
                "ENTRY_NOT_OFFERED",
                "The offer is no longer active due to a concurrent update.",
            )

        declined_res = await conn.execute(
            text("SELECT * FROM waitlist_entries WHERE id = :id AND org_id = :org_id"),
            {"id": entry_id, "org_id": org_id},
        )
        declined_entry = dict(declined_res.mappings().one())

        # Immediately offer the freed slot to the next eligible customer in queue
        next_offered = await offer_next_eligible_for_slot(
            org_id=org_id,
            professional_id=professional_id,
            start_at=declined_entry["start_at"],
            offer_minutes=int(org_settings["waitlist_offer_minutes"]),
            now=current_time,
            conn=conn,
        )

        return declined_entry, next_offered

async def confirm_waitlist_offer(
    *,
    entry_id: int,
    org_id: int,
    procedure_id: int,
    duration_minutes: int,
    notes: str | None = None,
    now: datetime | None = None,
) -> dict | None:
    """
    Confirms an active OFFERED waitlist entry within a single atomic transaction:
    1. Locks the professional row first to guarantee deadlock-free lock ordering.
    2. Re-reads the waitlist entry with FOR UPDATE.
    3. Idempotent retry: if already CONFIRMED and the corresponding appointment is still
       active (status != 'CANCELLED'), returns the entry + appointment without duplicating.
       If the appointment was later cancelled, raises CONFIRM_ENTRY_NOT_OFFERED (422).
    4. Validates OFFERED state, non-expired, no accepted blackout, and no active appointment.
    5. Inserts the new SCHEDULED appointment in the same connection, marks the entry CONFIRMED,
       and closes all other active entries (IN_QUEUE or OFFERED) for the slot with SLOT_BOOKED.

    Returns {"entry": dict, "appointment": dict, "already_confirmed": bool} or None (404).
    """
    current_time = now or datetime.now(UTC).replace(tzinfo=None)

    async with engine.begin() as conn:
        lookup_res = await conn.execute(
            text(
                """
                SELECT professional_id FROM waitlist_entries
                WHERE id = :id AND org_id = :org_id
                """
            ),
            {"id": entry_id, "org_id": org_id},
        )
        lookup_row = lookup_res.mappings().one_or_none()
        if lookup_row is None:
            return None

        professional_id = int(lookup_row["professional_id"])
        await lock_professional(conn, professional_id)

        entry_res = await conn.execute(
            text(
                """
                SELECT * FROM waitlist_entries
                WHERE id = :id AND org_id = :org_id
                FOR UPDATE
                """
            ),
            {"id": entry_id, "org_id": org_id},
        )
        entry_row = entry_res.mappings().one_or_none()
        if entry_row is None:
            return None

        entry = dict(entry_row)

        # Idempotent 200 retry path when entry is already CONFIRMED
        if entry["status"] == "CONFIRMED":
            existing_appt_res = await conn.execute(
                text(
                    """
                    SELECT * FROM appointments
                    WHERE organization_id = :org_id
                      AND professional_id = :professional_id
                      AND customer_id = :customer_id
                      AND start_at = :start_at
                      AND status != 'CANCELLED'
                    ORDER BY id DESC LIMIT 1
                    """
                ),
                {
                    "org_id": org_id,
                    "professional_id": professional_id,
                    "customer_id": entry["customer_id"],
                    "start_at": entry["start_at"],
                },
            )
            existing_appt = existing_appt_res.mappings().one_or_none()
            if existing_appt is None:
                raise WaitlistRuleError(
                    "CONFIRM_ENTRY_NOT_OFFERED",
                    "The scheduling of this confirmation has been canceled.",
                )
            return {
                "entry": entry,
                "appointment": dict(existing_appt),
                "already_confirmed": True,
            }

        # Check blackouts and active appointments for this slot
        schedule_cancelled, active_appointments, _ = await _fetch_slot_facts(
            conn,
            org_id=org_id,
            professional_id=professional_id,
            start_at=entry["start_at"],
            for_update=True,
        )

        confirm_fields = validate_offer_confirmation(
            entry,
            schedule_cancelled=schedule_cancelled,
            slot_has_active_appointment=len(active_appointments) > 0,
            now=current_time,
        )

        slot_start = entry["start_at"]
        slot_end = slot_start + timedelta(minutes=duration_minutes)

        # Insert the new SCHEDULED appointment in the same transaction
        await conn.execute(
            text(
                """
                INSERT INTO appointments (
                    organization_id, customer_id, professional_id, procedure_id,
                    start_at, end_at, status, notes
                )
                VALUES (
                    :org_id, :customer_id, :professional_id, :procedure_id,
                    :start_at, :end_at, 'SCHEDULED', :notes
                )
                """
            ),
            {
                "org_id": org_id,
                "customer_id": entry["customer_id"],
                "professional_id": professional_id,
                "procedure_id": procedure_id,
                "start_at": slot_start,
                "end_at": slot_end,
                "notes": notes,
            },
        )

        created_appt_res = await conn.execute(
            text(
                """
                SELECT * FROM appointments
                WHERE organization_id = :org_id
                  AND customer_id = :customer_id
                  AND professional_id = :professional_id
                  AND procedure_id = :procedure_id
                  AND start_at = :start_at
                  AND status = 'SCHEDULED'
                ORDER BY id DESC LIMIT 1
                """
            ),
            {
                "org_id": org_id,
                "customer_id": entry["customer_id"],
                "professional_id": professional_id,
                "procedure_id": procedure_id,
                "start_at": slot_start,
            },
        )
        created_appointment = dict(created_appt_res.mappings().one())

        # Mark winning waitlist entry as CONFIRMED
        win_update_res = await conn.execute(
            text(
                """
                UPDATE waitlist_entries
                SET status = :status,
                    exit_reason = :exit_reason,
                    expires_at = :expires_at,
                    next_offer_at = :next_offer_at
                WHERE id = :id
                  AND org_id = :org_id
                  AND status = 'OFFERED'
                  AND expires_at > :now
                """
            ),
            {
                "id": entry_id,
                "org_id": org_id,
                "now": current_time,
                **confirm_fields,
            },
        )
        if win_update_res.rowcount == 0:
            raise WaitlistRuleError(
                "CONFIRM_ENTRY_NOT_OFFERED",
                "The offer is no longer active due to a concurrent update.",
            )

        # Close all other active entries (IN_QUEUE or OFFERED) for the same slot
        await conn.execute(
            text(
                """
                UPDATE waitlist_entries
                SET status = 'CLOSED',
                    exit_reason = 'SLOT_BOOKED',
                    expires_at = NULL,
                    next_offer_at = NULL
                WHERE org_id = :org_id
                  AND professional_id = :professional_id
                  AND start_at = :start_at
                  AND id != :id
                  AND status IN ('IN_QUEUE', 'OFFERED')
                """
            ),
            {
                "org_id": org_id,
                "professional_id": professional_id,
                "start_at": slot_start,
                "id": entry_id,
            },
        )

        confirmed_res = await conn.execute(
            text("SELECT * FROM waitlist_entries WHERE id = :id AND org_id = :org_id"),
            {"id": entry_id, "org_id": org_id},
        )
        confirmed_entry = dict(confirmed_res.mappings().one())

        return {
            "entry": confirmed_entry,
            "appointment": created_appointment,
            "already_confirmed": False,
        }

async def get_waitlist_entry_by_id_and_org(
    *,
    entry_id: int,
    org_id: int,
) -> dict | None:
    async with engine.connect() as conn:
        res = await conn.execute(
            text("SELECT * FROM waitlist_entries WHERE id = :id AND org_id = :org_id"),
            {"id": entry_id, "org_id": org_id},
        )
        row = res.mappings().one_or_none()
        return dict(row) if row is not None else None

async def expire_overdue_offers(
    now: datetime | None = None,
    *,
    db_engine: AsyncEngine | None = None,
) -> dict[str, int]:
    """
    Processes all OFFERED waitlist entries with expires_at <= now.

    Each candidate entry is processed in its own isolated transaction:
    1. Locks the parent professional row first (`lock_professional`) to prevent deadlocks.
    2. Re-reads the waitlist entry with `FOR UPDATE` and verifies it is still OFFERED
       with `expires_at <= current_time` (ensuring idempotency).
    3. Applies pure rule `resolve_offer_expiration(..., was_viewed=entry['viewed_at'] is not None)`.
    4. Updates the row conditionally and writes system audit log (`actor_user_id=None`) in `conn`.
    5. Calls `offer_next_eligible_for_slot(..., conn=conn)` in the same transaction so the
       next eligible customer immediately receives the offer without leaving the slot open.
    """
    target_engine = db_engine or engine
    current_time = now or datetime.now(UTC).replace(tzinfo=None)

    async with target_engine.connect() as conn:
        candidates_res = await conn.execute(
            text(
                """
                SELECT id, professional_id FROM waitlist_entries
                WHERE status = 'OFFERED'
                  AND expires_at <= :now
                ORDER BY expires_at ASC, id ASC
                """
            ),
            {"now": current_time},
        )
        candidates = [dict(row) for row in candidates_res.mappings().all()]

    processed_count = 0
    offers_sent_count = 0
    errors_count = 0

    for candidate in candidates:
        entry_id = int(candidate["id"])
        professional_id = int(candidate["professional_id"])

        try:
            async with target_engine.begin() as conn:
                await lock_professional(conn, professional_id)

                entry_res = await conn.execute(
                    text(
                        """
                        SELECT * FROM waitlist_entries
                        WHERE id = :id
                        FOR UPDATE
                        """
                    ),
                    {"id": entry_id},
                )
                entry_row = entry_res.mappings().one_or_none()
                if entry_row is None:
                    continue

                entry = dict(entry_row)

                # Idempotency re-check: skip if already transitioned or not yet expired
                if (
                    entry["status"] != "OFFERED"
                    or entry["expires_at"] is None
                    or entry["expires_at"] > current_time
                ):
                    continue

                org_id = int(entry["org_id"])

                settings_res = await conn.execute(
                    text(
                        """
                        SELECT waitlist_max_attempts, waitlist_offer_minutes, waitlist_cooldown_minutes
                        FROM organization_settings
                        WHERE organization_id = :org_id
                        """
                    ),
                    {"org_id": org_id},
                )
                org_settings = settings_res.mappings().one()

                was_viewed = entry["viewed_at"] is not None
                resolution = resolve_offer_expiration(
                    entry,
                    was_viewed=was_viewed,
                    max_attempts=int(org_settings["waitlist_max_attempts"]),
                    cooldown_minutes=int(org_settings["waitlist_cooldown_minutes"]),
                    now=current_time,
                )

                update_res = await conn.execute(
                    text(
                        """
                        UPDATE waitlist_entries
                        SET status = :status,
                            attempts = :attempts,
                            unseen_expirations = :unseen_expirations,
                            exit_reason = :exit_reason,
                            joined_at = :joined_at,
                            expires_at = :expires_at,
                            next_offer_at = :next_offer_at,
                            viewed_at = :viewed_at
                        WHERE id = :id
                          AND status = 'OFFERED'
                          AND expires_at <= :now
                        """
                    ),
                    {
                        "id": entry_id,
                        "now": current_time,
                        **resolution,
                    },
                )
                if update_res.rowcount == 0:
                    continue

                await log_action_with_conn(
                    conn,
                    organization_id=org_id,
                    actor_user_id=None,
                    action="EXPIRE",
                    entity_type="WAITLIST_ENTRY",
                    entity_id=entry_id,
                    old_values={"status": "OFFERED", "viewed_at": entry["viewed_at"]},
                    new_values={
                        "status": resolution["status"],
                        "attempts": resolution["attempts"],
                        "unseen_expirations": resolution["unseen_expirations"],
                        "exit_reason": resolution["exit_reason"],
                    },
                    metadata={"source": "system", "task": "expire_overdue_offers"},
                    ip_address=None,
                )

                processed_count += 1

                # Chain offer to the next eligible customer in the same transaction (Item 7.2)
                next_offered = await offer_next_eligible_for_slot(
                    org_id=org_id,
                    professional_id=professional_id,
                    start_at=entry["start_at"],
                    offer_minutes=int(org_settings["waitlist_offer_minutes"]),
                    now=current_time,
                    conn=conn,
                )

                if next_offered is not None:
                    offers_sent_count += 1
                    await log_action_with_conn(
                        conn,
                        organization_id=org_id,
                        actor_user_id=None,
                        action="OFFER",
                        entity_type="WAITLIST_ENTRY",
                        entity_id=next_offered["id"],
                        old_values={"status": "IN_QUEUE"},
                        new_values={
                            "status": next_offered["status"],
                            "expires_at": next_offered["expires_at"].isoformat(),
                        },
                        metadata={
                            "source": "system",
                            "task": "expire_overdue_offers",
                            "trigger": "offer_expired",
                            "expired_entry_id": entry_id,
                        },
                        ip_address=None,
                    )

        except Exception:
            errors_count += 1
            logger.exception(
                "Failed to process expired waitlist offer entry_id=%s, professional_id=%s",
                entry_id,
                professional_id,
            )

    return {
        "processed": processed_count,
        "offers_sent": offers_sent_count,
        "errors": errors_count,
    }

async def cancel_waitlist_entries_for_schedule_window(
    conn: AsyncConnection,
    *,
    org_id: int,
    professional_id: int,
    window_start: datetime,
    window_end: datetime,
    blackout_id: int,
    actor_user_id: int | None,
    ip_address: str | None = None,
) -> list[dict]:
    """
    Cancels all active waitlist entries (IN_QUEUE or OFFERED) for a professional
    within [window_start, window_end) inside an active transaction (`conn`).

    Caller must acquire `lock_professional(conn, professional_id)` beforehand to preserve
    the global lock order (professional -> blackout -> waitlist_entries).
    """
    entries_res = await conn.execute(
        text(
            """
            SELECT * FROM waitlist_entries
            WHERE org_id = :org_id
              AND professional_id = :professional_id
              AND start_at >= :window_start
              AND start_at < :window_end
              AND status IN ('IN_QUEUE', 'OFFERED')
            ORDER BY id ASC
            FOR UPDATE
            """
        ),
        {
            "org_id": org_id,
            "professional_id": professional_id,
            "window_start": window_start,
            "window_end": window_end,
        },
    )
    active_entries = [dict(row) for row in entries_res.mappings().all()]
    if not active_entries:
        return []

    entry_ids = [int(row["id"]) for row in active_entries]

    await conn.execute(
        text(
            """
            UPDATE waitlist_entries
            SET status = 'CANCELLED',
                exit_reason = 'SCHEDULE_CANCELLED',
                expires_at = NULL,
                next_offer_at = NULL
            WHERE org_id = :org_id
              AND professional_id = :professional_id
              AND start_at >= :window_start
              AND start_at < :window_end
              AND status IN ('IN_QUEUE', 'OFFERED')
            """
        ),
        {
            "org_id": org_id,
            "professional_id": professional_id,
            "window_start": window_start,
            "window_end": window_end,
        },
    )

    for entry in active_entries:
        await log_action_with_conn(
            conn,
            organization_id=org_id,
            actor_user_id=actor_user_id,
            action="CANCEL",
            entity_type="WAITLIST_ENTRY",
            entity_id=int(entry["id"]),
            old_values={"status": entry["status"]},
            new_values={
                "status": "CANCELLED",
                "exit_reason": "SCHEDULE_CANCELLED",
            },
            metadata={
                "source": "api",
                "trigger": "schedule_cancelled",
                "blackout_id": blackout_id,
            },
            ip_address=ip_address,
        )

    updated_query = text(
        """
        SELECT * FROM waitlist_entries
        WHERE id IN :entry_ids
        ORDER BY id ASC
        """
    ).bindparams(bindparam("entry_ids", expanding=True))

    updated_res = await conn.execute(updated_query, {"entry_ids": entry_ids})
    return [dict(row) for row in updated_res.mappings().all()]

async def list_pending_waitlist_offers(
    *,
    org_id: int,
    professional_id: int | None = None,
    now: datetime | None = None,
) -> list[dict]:
    """
    Lists active OFFERED entries (expires_at > now) for an organization,
    enriched with customer/professional names and `seconds_remaining`.
    """
    current_time = now or datetime.now(UTC).replace(tzinfo=None)

    where_clauses = [
        "w.org_id = :org_id",
        "w.status = 'OFFERED'",
        "w.expires_at > :now",
    ]
    params: dict = {"org_id": org_id, "now": current_time}

    if professional_id is not None:
        where_clauses.append("w.professional_id = :professional_id")
        params["professional_id"] = professional_id

    query = f"""
        SELECT
            w.*,
            c.name AS customer_name,
            c.phone AS customer_phone,
            c.email AS customer_email,
            p.name AS professional_name
        FROM waitlist_entries w
        JOIN customers c ON c.id = w.customer_id
        JOIN professionals p ON p.id = w.professional_id
        WHERE {' AND '.join(where_clauses)}
        ORDER BY w.expires_at ASC, w.id ASC
    """

    async with engine.connect() as conn:
        res = await conn.execute(text(query), params)
        rows = res.mappings().all()

    offers: list[dict] = []
    for row in rows:
        item = dict(row)
        item["seconds_remaining"] = compute_offer_seconds_remaining(
            item["expires_at"],
            current_time,
        )
        offers.append(item)
    return offers


async def list_open_waitlist_queues(
    *,
    org_id: int,
    professional_id: int | None = None,
    now: datetime | None = None,
) -> list[dict]:
    """
    Lists open IN_QUEUE entries for an organization grouped by slot
    (professional_id, start_at), ordered by (joined_at ASC, id ASC) with
    1-based `position` and `in_cooldown` attached.
    """
    current_time = now or datetime.now(UTC).replace(tzinfo=None)

    where_clauses = [
        "w.org_id = :org_id",
        "w.status = 'IN_QUEUE'",
    ]
    params: dict = {"org_id": org_id}

    if professional_id is not None:
        where_clauses.append("w.professional_id = :professional_id")
        params["professional_id"] = professional_id

    query = f"""
        SELECT
            w.*,
            c.name AS customer_name,
            c.phone AS customer_phone,
            c.email AS customer_email,
            p.name AS professional_name
        FROM waitlist_entries w
        JOIN customers c ON c.id = w.customer_id
        JOIN professionals p ON p.id = w.professional_id
        WHERE {' AND '.join(where_clauses)}
        ORDER BY w.professional_id ASC, w.start_at ASC, w.joined_at ASC, w.id ASC
    """

    async with engine.connect() as conn:
        res = await conn.execute(text(query), params)
        rows = [dict(row) for row in res.mappings().all()]

    # Partition by (professional_id, start_at) so positions are 1..N per slot
    grouped: dict[tuple[int, datetime], list[dict]] = {}
    for row in rows:
        key = (int(row["professional_id"]), row["start_at"])
        grouped.setdefault(key, []).append(row)

    result: list[dict] = []
    for slot_entries in grouped.values():
        result.extend(compute_queue_positions(slot_entries, current_time))

    return result


async def list_pending_waitlist_notices(
    *,
    org_id: int,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    """
    Lists paginated pending customer notices for an organization:
    entries with notified_at IS NULL and exit_reason in NOTIFIABLE_EXIT_REASONS.
    """
    reasons = tuple(sorted(NOTIFIABLE_EXIT_REASONS))

    where_sql = """
        WHERE w.org_id = :org_id
          AND w.notified_at IS NULL
          AND w.status IN ('CLOSED', 'CANCELLED')
          AND w.exit_reason IN :reasons
    """

    count_query = text(
        f"""
        SELECT COUNT(*) FROM waitlist_entries w
        {where_sql}
        """
    ).bindparams(bindparam("reasons", expanding=True))

    items_query = text(
        f"""
        SELECT
            w.*,
            c.name AS customer_name,
            c.phone AS customer_phone,
            c.email AS customer_email,
            p.name AS professional_name
        FROM waitlist_entries w
        JOIN customers c ON c.id = w.customer_id
        JOIN professionals p ON p.id = w.professional_id
        {where_sql}
        ORDER BY w.id ASC
        LIMIT :limit OFFSET :offset
        """
    ).bindparams(bindparam("reasons", expanding=True))

    async with engine.connect() as conn:
        total_res = await conn.execute(
            count_query,
            {"org_id": org_id, "reasons": reasons},
        )
        total = int(total_res.scalar() or 0)

        items_res = await conn.execute(
            items_query,
            {
                "org_id": org_id,
                "reasons": reasons,
                "limit": limit,
                "offset": offset,
            },
        )
        items = [dict(row) for row in items_res.mappings().all()]

    return {
        "items": items,
        "total": total,
        "limit": limit,
        "offset": offset,
    }


async def mark_waitlist_notice_sent(
    *,
    entry_id: int,
    org_id: int,
    now: datetime | None = None,
) -> dict | None:
    """
    Idempotently sets `notified_at = COALESCE(notified_at, :now)` for a valid
    closed/cancelled notice entry.

    - Returns None if entry does not exist or belongs to another organization (route -> 404).
    - Raises WaitlistRuleError('ENTRY_NOT_NOTIFIABLE') if status/exit_reason is invalid (route -> 409).
    - Preserves original `notified_at` on subsequent calls.
    """
    current_time = now or datetime.now(UTC).replace(tzinfo=None)

    async with engine.begin() as conn:
        existing_res = await conn.execute(
            text("SELECT * FROM waitlist_entries WHERE id = :id AND org_id = :org_id"),
            {"id": entry_id, "org_id": org_id},
        )
        existing = existing_res.mappings().one_or_none()
        if existing is None:
            return None

        validate_waitlist_notice_mark(dict(existing))

        await conn.execute(
            text(
                """
                UPDATE waitlist_entries
                SET notified_at = COALESCE(notified_at, :now)
                WHERE id = :id
                  AND org_id = :org_id
                """
            ),
            {
                "id": entry_id,
                "org_id": org_id,
                "now": current_time,
            },
        )

        updated_res = await conn.execute(
            text("SELECT * FROM waitlist_entries WHERE id = :id AND org_id = :org_id"),
            {"id": entry_id, "org_id": org_id},
        )
        return dict(updated_res.mappings().one())
