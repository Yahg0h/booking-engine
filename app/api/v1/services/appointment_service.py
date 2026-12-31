"""
Services for appointment records and business rules.
"""

from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.api.v1.services.cache_service import (
    invalidate_availability_cache,
)
from app.api.v1.services.concurrency_errors import (
    InvalidAppointmentTransitionError,
    SlotConflictError,
    translate_db_conflict,
)
from app.api.v1.services.outbox_service import (
    EVENT_APPOINTMENT_SLOT_RELEASED,
    dispatch_outbox_event,
    insert_outbox_event,
)
from app.api.v1.services.procedure_service import search_procedure_by_id
from app.api.v1.services.professional_locks import lock_professionals
from app.api.v1.services.professional_service import search_professional_by_user_id
from app.api.v1.services.slot_lock import DEFAULT_SLOT_LOCK_TTL, slot_lock_key
from app.api.v1.services.slot_lock import acquire as acquire_slot_lock
from app.api.v1.services.slot_lock import release as release_slot_lock
from app.api.v1.services.user_service import search_user_by_id
from app.api.v1.services.waitlist_rules import SlotState, resolve_slot_status
from app.api.v1.services.waitlist_service import offer_next_eligible_for_slot
from app.database import engine


async def _lock_and_reload_appointment(
    conn: AsyncConnection,
    appointment_id: int,
    expected_professional_id: int,
    expected_start_at: datetime,
) -> dict:
    """
    Enforces Global Lock Ordering inside a transaction:
    1. Professional row (`lock_professionals`)
    2. Appointment row (`SELECT ... FOR UPDATE`)
    3. Re-verifies that professional_id and start_at did not change while waiting for the lock.
    """
    await lock_professionals(conn, [expected_professional_id])

    row_res = await conn.execute(
        text("SELECT * FROM appointments WHERE id = :id FOR UPDATE"),
        {"id": appointment_id},
    )
    row = row_res.mappings().one_or_none()
    if row is None:
        raise ValueError("Appointment not found or doesn't exist.")

    current = dict(row)
    if (
        int(current["professional_id"]) != int(expected_professional_id)
        or current["start_at"] != expected_start_at
    ):
        raise SlotConflictError(
            "Appointment slot or professional changed concurrently. Please try again."
        )

    return current


async def create_slot_atomically(
    *,
    organization_id: int,
    customer_id: int,
    professional_id: int,
    procedure_id: int,
    start_at: datetime,
    status: str = "SCHEDULED",
    notes: str | None = None,
) -> int | None:
    """
    Creates an appointment for one slot atomically, independent of HTTP request handling.

    Acquires a token-owned Redis lock, locks the professional, checks waitlist state
    and uncached availability, inserts the appointment, and invalidates availability
    cache after the transaction commits.

    Args:
        organization_id: ID of the organization that owns the appointment
        customer_id: ID of the customer booking the appointment
        professional_id: ID of the professional providing the service
        procedure_id: ID of the procedure being booked
        start_at: Requested appointment start time
        status: Initial appointment status
        notes: Optional appointment notes

    Returns:
        int | None: ID of the created appointment, if available

    Raises:
        SlotConflictError: If the slot is occupied, reserved, or concurrently claimed
        ValueError: If domain rules make the requested appointment invalid
    """
    from app.api.v1.services.availability_service import availability_service

    # Acquire distributed Redis lock before opening DB transaction
    lock_key = slot_lock_key(professional_id, start_at)
    lock_token = acquire_slot_lock(lock_key, ttl=DEFAULT_SLOT_LOCK_TTL)
    if lock_token is None:
        raise SlotConflictError("Slot no longer available. Please try again.")

    try:
        with translate_db_conflict():
            # Open DB transaction
            async with engine.begin() as conn:
                # Lock professional row first so subsequent reads see post-lock state
                await lock_professionals(conn, [professional_id])

                # Check active waitlist offers/queue inside critical section
                wl_res = await conn.execute(
                    text(
                        """
                        SELECT status FROM waitlist_entries
                        WHERE org_id = :org_id
                          AND professional_id = :professional_id
                          AND start_at = :start_at
                          AND status IN ('IN_QUEUE', 'OFFERED')
                        """
                    ),
                    {
                        "org_id": organization_id,
                        "professional_id": professional_id,
                        "start_at": start_at,
                    },
                )
                slot_entries = [dict(r) for r in wl_res.mappings().all()]
                slot_state = resolve_slot_status(slot_entries)
                if slot_state in (SlotState.OFFERED, SlotState.BLOCKED):
                    raise SlotConflictError(
                        "This time slot is reserved for the waitlist."
                    )

                # Final uncached availability check & INSERT
                available_slots = await availability_service(
                    organization_id, professional_id, procedure_id, start_at.date()
                )
                if start_at not in available_slots:
                    raise SlotConflictError("Selected time is not available.")

                procedure = await search_procedure_by_id(procedure_id)
                end_at = start_at + timedelta(minutes=procedure["duration_minutes"])

                create_query = """
                INSERT INTO appointments (
                    organization_id, customer_id, professional_id, procedure_id,
                    start_at, status, end_at, notes
                )
                VALUES (
                    :organization_id, :customer_id, :professional_id, :procedure_id,
                    :start_at, :status, :end_at, :notes
                )
                """
                await conn.execute(
                    text(create_query),
                    {
                        "organization_id": organization_id,
                        "customer_id": customer_id,
                        "professional_id": professional_id,
                        "procedure_id": procedure_id,
                        "start_at": start_at,
                        "status": status,
                        "end_at": end_at,
                        "notes": notes,
                    },
                )

                select_query = """
                SELECT id FROM appointments
                WHERE organization_id = :organization_id
                  AND customer_id = :customer_id
                  AND professional_id = :professional_id
                  AND procedure_id = :procedure_id
                  AND start_at = :start_at
                ORDER BY id DESC LIMIT 1
                """
                query = await conn.execute(
                    text(select_query),
                    {
                        "organization_id": organization_id,
                        "customer_id": customer_id,
                        "professional_id": professional_id,
                        "procedure_id": procedure_id,
                        "start_at": start_at,
                    },
                )
                appointment_id = query.scalar()
    finally:
        # Release Redis lock after COMMIT or ROLLBACK
        release_slot_lock(lock_key, lock_token)

    # Invalidate availability & listing caches per committed slot
    invalidate_availability_cache()

    return appointment_id


# DATABASE OPERATIONS
async def create_appointment(
    organization_id: int,
    customer_id: int,
    professional_id: int,
    procedure_id: int,
    start_at: datetime,
    status: str,
    end_at: datetime | None = None,
    notes: str | None = None,
) -> int | None:
    """
    Creates a single appointment by delegating to `create_slot_atomically`.
    """
    return await create_slot_atomically(
        organization_id=organization_id,
        customer_id=customer_id,
        professional_id=professional_id,
        procedure_id=procedure_id,
        start_at=start_at,
        status=status,
        notes=notes,
    )


async def search_appointment_by_id(appointment_id: int) -> dict | None:
    """
    Retrieves a single appointment by ID.

    Args:
        appointment_id: The ID of the appointment to fetch

    Returns:
        dict | None: The appointment record as a dictionary, or None if it does not exist
    """
    async with engine.connect() as conn:
        query = await conn.execute(
            text("SELECT * FROM appointments WHERE id = :id"), {"id": appointment_id}
        )
        appointment = query.mappings().one_or_none()

    return appointment


async def list_appointments_filtered(
    organization_id: int | None,
    customer_id: int | None,
    professional_id: int | None,
    procedure_id: int | None,
    start_at: datetime | None,
    end_at: datetime | None,
    status: str | None,
) -> list[dict] | None:
    """
    Lists appointments using dynamic filters.

    Args:
        organization_id: The organization ID filter (optional)
        customer_id: The customer ID filter (optional)
        professional_id: The professional ID filter (optional)
        procedure_id: The procedure ID filter (optional)
        start_at: The appointment start time filter (optional)
        end_at: The appointment end time filter (optional)
        status: The status filter (optional)

    Returns:
        list[dict] | None: A list of matching appointment records, or None if no results are found
    """
    async with engine.connect() as conn:
        query = "SELECT * FROM appointments WHERE 1=1"
        params = {}

        if organization_id is not None:
            query += " AND organization_id = :organization_id"
            params["organization_id"] = organization_id
        if customer_id is not None:
            query += " AND customer_id = :customer_id"
            params["customer_id"] = customer_id
        if professional_id is not None:
            query += " AND professional_id = :professional_id"
            params["professional_id"] = professional_id
        if procedure_id is not None:
            query += " AND procedure_id = :procedure_id"
            params["procedure_id"] = procedure_id
        if start_at is not None:
            query += " AND start_at = :start_at"
            params["start_at"] = start_at
        if end_at is not None:
            query += " AND end_at = :end_at"
            params["end_at"] = end_at
        if status is not None:
            query += " AND status = :status"
            params["status"] = status

        results = await conn.execute(text(query), params)
        appointments = results.mappings().all()

        registered_appointments = [dict(appoint_row) for appoint_row in appointments]

    return registered_appointments


async def list_appointments_by_time_frame(
    organization_id: int, professional_id: int, start_at: datetime, end_at: datetime
) -> list[dict] | None:
    """
    Lists appointments that overlap a time frame for a specific professional.

    Args:
        organization_id: The organization that owns the appointments
        professional_id: The professional whose appointments are checked
        start_at: The lower bound of the requested time interval
        end_at: The upper bound of the requested time interval

    Returns:
        list[dict] | None: The overlapping appointment records, or None if no records are found
    """
    async with engine.connect() as conn:
        search_query = """
            SELECT id, start_at, end_at
            FROM appointments
            WHERE organization_id = :organization_id
              AND professional_id = :professional_id
              AND active_slot IS NOT NULL
              AND start_at < :end_at
              AND end_at > :start_at
        """
        query = await conn.execute(
            text(search_query),
            {
                "organization_id": organization_id,
                "professional_id": professional_id,
                "start_at": start_at,
                "end_at": end_at,
            },
        )
        results = query.mappings().all()

        registered_appointments = [dict(appoint_row) for appoint_row in results]

    return registered_appointments


async def update_appointments(
    id: int,
    organization_id: int,
    customer_id: int,
    professional_id: int,
    procedure_id: int,
    start_at: datetime | None,
    end_at: datetime | None,
    status: str | None,
    notes: str | None,
) -> dict | None:
    """
    Updates an appointment's status or reschedules it to another slot.

    Rescheduling locks the origin and destination slots and professionals, validates
    the appointment state and destination availability, replaces the appointment,
    offers the freed origin slot to an eligible waitlist entry, and records an outbox
    event in the same transaction. Status-only changes use the cancellation flow or
    enforce the appointment state machine. Returns None when no fields effectively change.

    Args:
        id: ID of the appointment to update
        organization_id: ID of the organization that owns the appointment
        customer_id: ID of the customer associated with the appointment
        professional_id: ID of the target professional
        procedure_id: ID of the procedure being booked
        start_at: Optional destination start time for rescheduling
        end_at: Optional end time (the procedure duration determines it on reschedule)
        status: Optional target appointment status
        notes: Optional appointment notes

    Returns:
        dict | None: Updated appointment data, or None if not found or unchanged

    Raises:
        InvalidAppointmentTransitionError: If the requested status conflicts with rescheduling
        SlotConflictError: If the appointment or destination slot cannot be updated
    """
    from app.api.v1.services.availability_service import availability_service
    from app.api.v1.services.organization_settings_service import (
        get_organization_settings,
    )

    status_value = status.value if hasattr(status, "value") else status

    # Unchecked initial read to discover origin slot lock key
    existing = await search_appointment_by_id(id)
    if existing is None:
        return None
    existing_dict = dict(existing)

    initial_prof_id = int(existing_dict["professional_id"])
    initial_start_at = existing_dict["start_at"]
    target_prof_id = int(professional_id)

    is_reschedule = (start_at is not None) or (target_prof_id != initial_prof_id)
    effective_start_at = start_at if start_at is not None else initial_start_at

    # Reject invalid status combined with reschedule (Rule #3)
    if is_reschedule and status_value is not None and status_value != "SCHEDULED":
        raise InvalidAppointmentTransitionError(
            "Rescheduling an appointment requires status to be 'SCHEDULED' or omitted."
        )

    # 1. Pure CANCELLED / NO_SHOW transition (no reschedule)
    if status_value in ("CANCELLED", "NO_SHOW") and not is_reschedule:
        settings = await get_organization_settings(
            int(existing_dict["organization_id"])
        )
        offer_minutes = int(settings["waitlist_offer_minutes"]) if settings else 13
        now_naive = datetime.now(UTC).replace(tzinfo=None)

        await cancel_appointment_with_waitlist(
            appointment=existing_dict,
            offer_minutes=offer_minutes,
            now=now_naive,
            target_status=status_value,
            notes=notes,
        )
        updated = await search_appointment_by_id(id)
        return dict(updated) if updated is not None else None

    # Acquire Redis slot lock(s) in deterministic lexicographical order
    keys_to_lock = {slot_lock_key(initial_prof_id, initial_start_at)}
    if is_reschedule:
        keys_to_lock.add(slot_lock_key(target_prof_id, effective_start_at))
    ordered_keys = sorted(keys_to_lock)

    acquired_locks: list[tuple[str, str]] = []
    for key in ordered_keys:
        token = acquire_slot_lock(key, ttl=DEFAULT_SLOT_LOCK_TTL)
        if token is None:
            for prev_key, prev_token in reversed(acquired_locks):
                release_slot_lock(prev_key, prev_token)
            raise SlotConflictError(
                "Slot is currently being updated. Please try again."
            )
        acquired_locks.append((key, token))

    outbox_event_id: int | None = None
    try:
        with translate_db_conflict():
            async with engine.begin() as conn:
                # Global Lock Ordering: professionals first, then appointment FOR UPDATE
                await lock_professionals(conn, [initial_prof_id, target_prof_id])

                current = await _lock_and_reload_appointment(
                    conn,
                    appointment_id=id,
                    expected_professional_id=initial_prof_id,
                    expected_start_at=initial_start_at,
                )
                current_status = current["status"]

                # ========================================================
                # PATH A: RESCHEDULE (new time OR new professional -> Cancel + Insert)
                # ========================================================
                if is_reschedule:
                    if current_status != "SCHEDULED":
                        raise SlotConflictError(
                            f"Cannot reschedule appointment with status '{current_status}'."
                        )

                    procedure = await search_procedure_by_id(procedure_id)
                    computed_end_at = effective_start_at + timedelta(
                        minutes=procedure["duration_minutes"]
                    )

                    is_same_slot = (
                        target_prof_id == initial_prof_id
                        and effective_start_at == initial_start_at
                    )

                    if not is_same_slot:
                        available_slots = await availability_service(
                            organization_id,
                            target_prof_id,
                            procedure_id,
                            effective_start_at.date(),
                        )
                        if effective_start_at not in available_slots:
                            raise SlotConflictError("Selected time is not available.")

                    wl_res = await conn.execute(
                        text(
                            """
                            SELECT status FROM waitlist_entries
                            WHERE org_id = :org_id
                              AND professional_id = :professional_id
                              AND start_at = :start_at
                              AND status IN ('IN_QUEUE', 'OFFERED')
                            """
                        ),
                        {
                            "org_id": organization_id,
                            "professional_id": target_prof_id,
                            "start_at": effective_start_at,
                        },
                    )
                    dest_entries = [dict(r) for r in wl_res.mappings().all()]
                    if resolve_slot_status(dest_entries) in (
                        SlotState.OFFERED,
                        SlotState.BLOCKED,
                    ):
                        raise SlotConflictError(
                            "This time slot is reserved for the waitlist."
                        )

                    # Free the active slot before inserting the replacement appointment.
                    await conn.execute(
                        text(
                            "UPDATE appointments SET status = 'CANCELLED' WHERE id = :id"
                        ),
                        {"id": id},
                    )

                    # Link the replacement appointment to the original appointment.
                    new_notes = notes if notes is not None else current.get("notes")

                    await conn.execute(
                        text(
                            """
                            INSERT INTO appointments (
                                organization_id, customer_id, professional_id, procedure_id,
                                start_at, end_at, status, notes, rescheduled_from_id
                            )
                            VALUES (
                                :organization_id, :customer_id, :professional_id, :procedure_id,
                                :start_at, :end_at, 'SCHEDULED', :notes, :rescheduled_from_id
                            )
                            """
                        ),
                        {
                            "organization_id": organization_id,
                            "customer_id": customer_id,
                            "professional_id": target_prof_id,
                            "procedure_id": procedure_id,
                            "start_at": effective_start_at,
                            "end_at": computed_end_at,
                            "notes": new_notes,
                            "rescheduled_from_id": id,
                        },
                    )

                    new_id_res = await conn.execute(text("SELECT LAST_INSERT_ID()"))
                    new_appointment_id = int(new_id_res.scalar())

                    # Offer the freed origin slot to the next eligible waitlist entry.
                    if not is_same_slot:
                        settings = await get_organization_settings(int(organization_id))
                        offer_minutes = (
                            int(settings["waitlist_offer_minutes"]) if settings else 13
                        )
                        now_naive = datetime.now(UTC).replace(tzinfo=None)

                        offered_entry = await offer_next_eligible_for_slot(
                            org_id=int(organization_id),
                            professional_id=initial_prof_id,
                            start_at=initial_start_at,
                            offer_minutes=offer_minutes,
                            now=now_naive,
                            conn=conn,
                        )

                        # Persist the freed-slot event in the same transaction.
                        outbox_event_id = await insert_outbox_event(
                            conn,
                            event_type=EVENT_APPOINTMENT_SLOT_RELEASED,
                            aggregate_id=id,
                            payload={
                                "appointment_id": id,
                                "rescheduled_to_id": new_appointment_id,
                                "organization_id": int(organization_id),
                                "professional_id": initial_prof_id,
                                "start_at": initial_start_at.isoformat(),
                                "reason": "RESCHEDULED",
                                "offered_waitlist_entry_id": (
                                    int(offered_entry["id"])
                                    if offered_entry is not None
                                    else None
                                ),
                            },
                        )

                    retrieve_new = await conn.execute(
                        text("SELECT * FROM appointments WHERE id = :id"),
                        {"id": new_appointment_id},
                    )
                    updated_app = retrieve_new.mappings().one_or_none()
                    result_dict = dict(updated_app) if updated_app is not None else None

                # ========================================================
                # PATH B: METADATA / NON-RESCHEDULE STATUS UPDATE
                # ========================================================
                else:
                    is_reopening = status_value == "SCHEDULED" and current_status in (
                        "CANCELLED",
                        "NO_SHOW",
                    )

                    if status_value == "COMPLETED" and current_status != "SCHEDULED":
                        raise SlotConflictError(
                            f"Cannot mark appointment as COMPLETED from status '{current_status}'."
                        )
                    if status_value == "SCHEDULED" and current_status == "COMPLETED":
                        raise SlotConflictError(
                            "Cannot reopen a COMPLETED appointment."
                        )

                    updates: list[str] = []
                    params: dict = {"id": id}

                    if customer_id != int(current["customer_id"]):
                        updates.append("customer_id = :customer_id")
                        params["customer_id"] = customer_id

                    # Rule #2: Changing procedure without start_at recalculates end_at
                    if int(procedure_id) != int(current["procedure_id"]):
                        if current_status != "SCHEDULED":
                            raise InvalidAppointmentTransitionError(
                                f"Cannot change procedure on appointment with status '{current_status}'."
                            )
                        procedure = await search_procedure_by_id(procedure_id)
                        recalculated_end_at = initial_start_at + timedelta(
                            minutes=procedure["duration_minutes"]
                        )
                        updates.append("procedure_id = :procedure_id")
                        params["procedure_id"] = procedure_id
                        updates.append("end_at = :end_at")
                        params["end_at"] = recalculated_end_at

                    if is_reopening:
                        wl_res = await conn.execute(
                            text(
                                """
                                SELECT status FROM waitlist_entries
                                WHERE org_id = :org_id
                                  AND professional_id = :professional_id
                                  AND start_at = :start_at
                                  AND status IN ('IN_QUEUE', 'OFFERED')
                                """
                            ),
                            {
                                "org_id": organization_id,
                                "professional_id": initial_prof_id,
                                "start_at": initial_start_at,
                            },
                        )
                        slot_entries = [dict(r) for r in wl_res.mappings().all()]
                        if resolve_slot_status(slot_entries) in (
                            SlotState.OFFERED,
                            SlotState.BLOCKED,
                        ):
                            raise SlotConflictError(
                                "This time slot is reserved for the waitlist."
                            )

                    if status_value is not None and status_value != current_status:
                        updates.append("status = :status")
                        params["status"] = status_value

                    if notes is not None and notes != current.get("notes"):
                        updates.append("notes = :notes")
                        params["notes"] = notes

                    if not updates:
                        return None

                    query = (
                        f"UPDATE appointments SET {', '.join(updates)} WHERE id = :id"
                    )
                    await conn.execute(text(query), params)

                    retrieve_query = await conn.execute(
                        text("SELECT * FROM appointments WHERE id = :id"), {"id": id}
                    )
                    updated_app = retrieve_query.mappings().one_or_none()
                    result_dict = dict(updated_app) if updated_app is not None else None
    finally:
        for key, token in reversed(acquired_locks):
            release_slot_lock(key, token)

    invalidate_availability_cache()

    # Dispatch outbox task after COMMIT
    if outbox_event_id is not None:
        dispatch_outbox_event(outbox_event_id)

    return result_dict


async def appointment_completed(appointment_id: int) -> bool:
    """
    Marks a SCHEDULED appointment as COMPLETED using Redis lock + FOR UPDATE re-read.

    Args:
        appointment_id: The ID of the appointment to update

    Returns:
        bool: True when the update is successful
    """
    existing = await search_appointment_by_id(appointment_id)
    if existing is None:
        return False

    initial_prof_id = int(existing["professional_id"])
    initial_start_at = existing["start_at"]

    lock_key = slot_lock_key(initial_prof_id, initial_start_at)
    lock_token = acquire_slot_lock(lock_key, ttl=DEFAULT_SLOT_LOCK_TTL)
    if lock_token is None:
        raise SlotConflictError("Slot is currently being updated. Please try again.")

    try:
        with translate_db_conflict():
            async with engine.begin() as conn:
                current = await _lock_and_reload_appointment(
                    conn,
                    appointment_id=appointment_id,
                    expected_professional_id=initial_prof_id,
                    expected_start_at=initial_start_at,
                )
                if current["status"] != "SCHEDULED":
                    raise SlotConflictError(
                        f"Cannot mark appointment as COMPLETED from status '{current['status']}'."
                    )
                await conn.execute(
                    text("UPDATE appointments SET status = 'COMPLETED' WHERE id = :id"),
                    {"id": appointment_id},
                )
    finally:
        release_slot_lock(lock_key, lock_token)

    invalidate_availability_cache()
    return True


async def appointment_canceled(
    appointment_id: int,
    conn: AsyncConnection | None = None,
) -> bool:
    """
    Marks an appointment as canceled.
    When called without an external connection, delegates to the unified
    `cancel_appointment_with_waitlist` flow so locking, re-read, and waitlist
    offers behave identically across all routes (including ROOT).

    Args:
        appointment_id: The ID of the appointment to update

    Returns:
        bool: True when the update is successful
    """
    if conn is not None:
        with translate_db_conflict():
            await conn.execute(
                text("UPDATE appointments SET status = 'CANCELLED' WHERE id = :id"),
                {"id": appointment_id},
            )
        return True

    from app.api.v1.services.organization_settings_service import (
        get_organization_settings,
    )

    existing = await search_appointment_by_id(appointment_id)
    if existing is None:
        return False

    appointment_dict = dict(existing)
    settings = await get_organization_settings(int(appointment_dict["organization_id"]))
    offer_minutes = int(settings["waitlist_offer_minutes"]) if settings else 13
    now_naive = datetime.now(UTC).replace(tzinfo=None)

    is_canceled, _ = await cancel_appointment_with_waitlist(
        appointment=appointment_dict,
        offer_minutes=offer_minutes,
        now=now_naive,
        target_status="CANCELLED",
    )
    return is_canceled


async def cancel_appointment_with_waitlist(
    *,
    appointment: dict,
    offer_minutes: int,
    now: datetime,
    target_status: str = "CANCELLED",
    notes: str | None = None,
) -> tuple[bool, dict | None]:
    """
    Executes the unified cancellation or no-show transition for an appointment.

    Acquires a token-owned Redis slot lock, locks the professional and appointment
    rows with `FOR UPDATE`, validates that the appointment is still `SCHEDULED`,
    updates its status (and optional notes), offers the freed slot to the next
    eligible waitlist entry, persists an outbox event in the same transaction,
    releases the Redis lock, invalidates availability caches, and dispatches the
    outbox task post-commit.

    Args:
        appointment: Snapshot dictionary of the appointment to cancel
        offer_minutes: Offer expiration duration in minutes for the next waitlist entry
        now: Current UTC naive timestamp
        target_status: Final status to apply (`CANCELLED` or `NO_SHOW`)
        notes: Optional updated notes to persist atomically with the status change

    Returns:
        tuple[bool, dict | None]: `(True, offered_entry)` where `offered_entry` is
            the newly offered waitlist record or `None` if no eligible entry exists

    Raises:
        ValueError: If `target_status` is not `CANCELLED` or `NO_SHOW`, or if the
            appointment no longer exists
        SlotConflictError: If the slot lock is busy, the slot/professional changed
            concurrently, the appointment is not `SCHEDULED`, or a DB lock/deadlock
            conflict occurs
    """
    if target_status not in ("CANCELLED", "NO_SHOW"):
        raise ValueError(f"Invalid cancellation target status: {target_status}")

    appointment_id = int(appointment["id"])
    initial_prof_id = int(appointment["professional_id"])
    initial_start_at = appointment["start_at"]

    lock_key = slot_lock_key(initial_prof_id, initial_start_at)
    lock_token = acquire_slot_lock(lock_key, ttl=DEFAULT_SLOT_LOCK_TTL)
    if lock_token is None:
        raise SlotConflictError("Slot is currently being updated. Please try again.")

    outbox_event_id: int | None = None
    try:
        with translate_db_conflict():
            async with engine.begin() as conn:
                current = await _lock_and_reload_appointment(
                    conn,
                    appointment_id=appointment_id,
                    expected_professional_id=initial_prof_id,
                    expected_start_at=initial_start_at,
                )

                if current["status"] != "SCHEDULED":
                    raise SlotConflictError(
                        f"Cannot transition appointment from '{current['status']}' to '{target_status}'."
                    )

                if notes is not None:
                    await conn.execute(
                        text(
                            "UPDATE appointments SET status = :status, notes = :notes WHERE id = :id"
                        ),
                        {"status": target_status, "notes": notes, "id": appointment_id},
                    )
                else:
                    await conn.execute(
                        text("UPDATE appointments SET status = :status WHERE id = :id"),
                        {"status": target_status, "id": appointment_id},
                    )

                offered_entry = await offer_next_eligible_for_slot(
                    org_id=int(current["organization_id"]),
                    professional_id=initial_prof_id,
                    start_at=initial_start_at,
                    offer_minutes=offer_minutes,
                    now=now,
                    conn=conn,
                )

                # Persist the slot-release event in the same transaction.
                outbox_event_id = await insert_outbox_event(
                    conn,
                    event_type=EVENT_APPOINTMENT_SLOT_RELEASED,
                    aggregate_id=appointment_id,
                    payload={
                        "appointment_id": appointment_id,
                        "organization_id": int(current["organization_id"]),
                        "professional_id": initial_prof_id,
                        "start_at": initial_start_at.isoformat(),
                        "reason": target_status,
                        "offered_waitlist_entry_id": (
                            int(offered_entry["id"])
                            if offered_entry is not None
                            else None
                        ),
                    },
                )
    finally:
        release_slot_lock(lock_key, lock_token)

    invalidate_availability_cache()

    # Dispatch outbox task after COMMIT
    if outbox_event_id is not None:
        dispatch_outbox_event(outbox_event_id)

    return True, offered_entry


# Access verification function
async def check_appointment_access(user_id: int, organization_id: int):
    """
    Validates whether a user can access appointment records for an organization.
    OWNER, STAFF and ROOT can access it.

    Args:
        user_id: The ID of the user being checked
        organization_id: The organization context to validate against

    Returns:
        bool: True if the user has access, otherwise False
    """
    is_owner = await search_user_by_id(user_id)
    is_professional = await search_professional_by_user_id(user_id)

    user_is_root = is_owner["organization_id"] is None
    user_is_owner_role = is_owner["role"] == "OWNER"
    user_owns_org = is_owner["organization_id"] == organization_id
    user_is_staff = (
        is_professional is not None
        and is_professional["organization_id"] == organization_id
    )

    if user_is_root:
        return True

    return user_owns_org and (user_is_owner_role or user_is_staff)
