"""
Services for appointment records and business rules.
"""

from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.api.v1.services.cache_service import invalidate_pattern
from app.api.v1.services.concurrency_errors import (
    SlotConflictError,
    translate_db_conflict,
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


# DATABASE OPERATIONS
async def create_appointment(organization_id: int, customer_id: int, professional_id: int, procedure_id: int,
                             start_at: datetime, status: str, end_at: datetime | None = None, notes: str | None = None) -> int | None:
    """
    Creates a new appointment after validating scheduling availability.

    Args:
        organization_id: The organization that owns the appointment
        customer_id: The ID of the customer booking the appointment
        professional_id: The ID of the professional providing the service
        procedure_id: The ID of the selected procedure
        start_at: The appointment start date and time
        status: The appointment status value to persist
        end_at: The optional appointment end date and time
        notes: Additional notes for the appointment

    Returns:
        int | None: The newly created appointment ID, or None if no appointment was created

    Raises:
        ValueError: If the requested time slot is no longer available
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
                    raise SlotConflictError("This time slot is reserved for the waitlist.")

                # Final uncached availability check & INSERT
                available_slots = await availability_service(
                    organization_id, professional_id, procedure_id, start_at.date()
                )
                if start_at not in available_slots:
                    raise ValueError("Selected time is not available.")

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

    # Invalidate cached appointment listings post-COMMIT
    invalidate_pattern("cache:list_appointments:*")

    return appointment_id

async def search_appointment_by_id(appointment_id: int) -> dict | None:
    """
    Retrieves a single appointment by ID.

    Args:
        appointment_id: The ID of the appointment to fetch

    Returns:
        dict | None: The appointment record as a dictionary, or None if it does not exist
    """
    async with engine.connect() as conn:
        query = await conn.execute(text("SELECT * FROM appointments WHERE id = :id"), {"id": appointment_id})
        appointment = query.mappings().one_or_none()

    return appointment

async def list_appointments_filtered(organization_id: int | None,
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

async def list_appointments_by_time_frame(organization_id: int, professional_id: int, start_at: datetime, end_at: datetime) -> list[dict] | None:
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
              AND start_at < :end_at
              AND end_at > :start_at
        """
        query = await conn.execute(text(search_query), {"organization_id": organization_id, "professional_id": professional_id,
                                                        "start_at": start_at, "end_at": end_at})
        results = query.mappings().all()

        registered_appointments = [dict(appoint_row) for appoint_row in results]

    return registered_appointments

async def update_appointments(id: int, organization_id: int, customer_id: int,
                               professional_id: int, procedure_id: int, start_at: datetime | None,
                               end_at: datetime | None, status: str | None, notes: str | None) -> dict | None:
    """
    Updates an appointment while validating the selected time slot.

    Args:
        id: The ID of the appointment to update
        organization_id: The organization owning the appointment
        customer_id: The customer ID associated with the appointment
        professional_id: The professional assigned to the appointment
        procedure_id: The procedure selected for the appointment
        start_at: The new appointment start time (optional)
        end_at: The new appointment end time (optional)
        status: The new appointment status (optional)
        notes: Updated appointment notes (optional)

    Returns:
        dict | None: The updated appointment record, or None if no fields were changed

    Raises:
        ValueError: If the updated time is unavailable for booking
    """
    from app.api.v1.services.availability_service import availability_service
    with translate_db_conflict():
        async with engine.begin() as conn:
            # Build dyanmic query where only the fields chosen are updated
            updates = []
            params = {"id": id}

            if start_at is not None and end_at is not None:
                # Check if the hour the user wants is available for booking
                available_slots = await availability_service(organization_id, professional_id, procedure_id, start_at.date())
                if start_at not in available_slots:
                    # If not, raise ValueError
                    raise ValueError("Selected time is not available.")

                # Get the procedure's official duration time
                # and update the estimated end time for the appointment.
                procedure = await search_procedure_by_id(procedure_id)
                end_at = start_at + timedelta(minutes=procedure["duration_minutes"])

                updates.append("start_at = :start_at")
                params["start_at"] = start_at

                updates.append("end_at = :end_at")
                params["end_at"] = end_at

            if status is not None:
                updates.append("status = :status")
                params["status"] = status

            if notes is not None:
                updates.append("notes = :notes")
                params["notes"] = notes

            if not updates:
                return None

            query = f"UPDATE appointments SET {', '.join(updates)} WHERE id = :id"

            await conn.execute(text(query), params)

            retrieve_query = await conn.execute(text("SELECT * FROM appointments WHERE id = :id"), {"id": id})
            updated_app = retrieve_query.mappings().one_or_none()

    return updated_app

async def appointment_completed(appointment_id: int) -> bool:
    """
    Marks an appointment as completed.

    Args:
        appointment_id: The ID of the appointment to update

    Returns:
        bool: True when the update is successful
    """
    with translate_db_conflict():
        async with engine.begin() as conn:
            status = 'COMPLETED'
            await conn.execute(text("UPDATE appointments SET status = :status WHERE id = :id"), {"status": status, "id": appointment_id})
    return True

async def appointment_canceled(
    appointment_id: int,
    conn: AsyncConnection | None = None,
) -> bool:
    """
    Marks an appointment as canceled. Uses an existing connection if provided.
    """
    with translate_db_conflict():
        if conn is not None:
            await conn.execute(
                text("UPDATE appointments SET status = 'CANCELLED' WHERE id = :id"),
                {"id": appointment_id},
            )
            return True

        async with engine.begin() as new_conn:
            await new_conn.execute(
                text("UPDATE appointments SET status = 'CANCELLED' WHERE id = :id"),
                {"id": appointment_id},
            )
    return True

async def cancel_appointment_with_waitlist(
    *,
    appointment: dict,
    offer_minutes: int,
    now: datetime,
) -> tuple[bool, dict | None]:
    """
    Cancels an appointment and offers the freed slot to the next eligible
    waitlist entry within a single atomic transaction (Item 5.1).

    Returns (is_canceled, offered_entry_or_none).
    """
    with translate_db_conflict():
        async with engine.begin() as conn:
            await lock_professionals(conn, [int(appointment["professional_id"])])
            await appointment_canceled(appointment["id"], conn=conn)

            offered_entry = await offer_next_eligible_for_slot(
                org_id=int(appointment["organization_id"]),
                professional_id=int(appointment["professional_id"]),
                start_at=appointment["start_at"],
                offer_minutes=offer_minutes,
                now=now,
                conn=conn,
            )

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
    user_is_staff = is_professional is not None and is_professional["organization_id"] == organization_id

    if user_is_root:
        return True

    return user_owns_org and (user_is_owner_role or user_is_staff)
