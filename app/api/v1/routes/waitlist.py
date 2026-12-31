"""
Routes for managing waitlist entries.
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from app.api.v1.middleware.rate_limiter import limiter
from app.api.v1.schemas.schemas import WaitlistEntryCreate, WaitlistOfferConfirm
from app.api.v1.services.audit_service import get_ip_from_request, log_action
from app.api.v1.services.auth_service import verify_user_token
from app.api.v1.services.concurrency_errors import SlotConflictError
from app.api.v1.services.customer_service import search_customer_by_id
from app.api.v1.services.datetime_utils import normalize_start_at
from app.api.v1.services.procedure_service import search_procedure_by_id
from app.api.v1.services.professional_service import search_professional_by_id
from app.api.v1.services.user_service import search_user_by_id
from app.api.v1.services.waitlist_rules import WaitlistRuleError
from app.api.v1.services.waitlist_service import (
    confirm_waitlist_offer,
    create_waitlist_entry,
    decline_waitlist_offer,
    get_waitlist_entry_by_id_and_org,
    list_open_waitlist_queues,
    list_pending_waitlist_notices,
    list_pending_waitlist_offers,
    mark_waitlist_notice_sent,
    mark_waitlist_offer_opened,
    remove_waitlist_entry,
)
from app.config import API_VERSION

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1")

WAITLIST_ERROR_STATUS_MAP: dict[str, int] = {
    "SLOT_CANCELLED": 422,
    "SLOT_IS_FREE": 422,
    "CUSTOMER_ALREADY_BOOKED": 409,
    "DUPLICATE_ACTIVE_ENTRY": 409,
    "ENTRY_CURRENTLY_OFFERED": 422,
    "ENTRY_NOT_IN_QUEUE": 409,
    "ENTRY_NOT_OFFERED": 409,
    "OFFER_EXPIRED": 409,
    "CONFIRM_ENTRY_NOT_OFFERED": 422,
    "CONFIRM_OFFER_EXPIRED": 422,
    "SLOT_ALREADY_BOOKED": 409,
    "ENTRY_NOT_NOTIFIABLE": 409,
}


async def require_waitlist_operator(
    user_id: int = Depends(verify_user_token),
) -> tuple[int, int]:
    """
    Enforces that an active organization OWNER or STAFF user can operate the waitlist.

    Args:
        user_id: The ID of the authenticated user

    Returns:
        tuple[int, int]: The authenticated user ID and organization ID

    Raises:
        HTTPException: If the user is inactive, has no organization, or does not have an operator role
    """
    user = await search_user_by_id(user_id)
    if (
        not user
        or not bool(user.get("is_active"))
        or user["organization_id"] is None
        or user["role"] not in ("OWNER", "STAFF")
    ):
        raise HTTPException(
            status_code=403,
            detail="You aren't allowed to perform this action.",
        )
    return user_id, int(user["organization_id"])


# ==========================================
# PANEL READ ROUTES
# ==========================================


@router.get("/waitlist/offers", status_code=200)
@limiter.limit("60/minute")
async def get_pending_waitlist_offers_route(
    request: Request,
    professional_id: int | None = None,
    operator: tuple[int, int] = Depends(require_waitlist_operator),
):
    """
    Lists active offered waitlist entries for the operator's organization.

    Args:
        request: The FastAPI request object
        professional_id: The professional ID filter (optional)
        operator: The authenticated operator and organization IDs

    Returns:
        list[dict]: Active offered waitlist entries
    """
    _, org_id = operator
    return await list_pending_waitlist_offers(
        org_id=org_id,
        professional_id=professional_id,
    )


@router.get("/waitlist/queues", status_code=200)
@limiter.limit("60/minute")
async def get_open_waitlist_queues_route(
    request: Request,
    professional_id: int | None = None,
    operator: tuple[int, int] = Depends(require_waitlist_operator),
):
    """
    Lists open waitlist queue entries with 1-based positions.

    Args:
        request: The FastAPI request object
        professional_id: The professional ID filter (optional)
        operator: The authenticated operator and organization IDs

    Returns:
        list[dict]: Open waitlist entries grouped and ordered by queue position
    """
    _, org_id = operator
    return await list_open_waitlist_queues(
        org_id=org_id,
        professional_id=professional_id,
    )


@router.get("/waitlist/notices", status_code=200)
@limiter.limit("60/minute")
async def get_pending_waitlist_notices_route(
    request: Request,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    operator: tuple[int, int] = Depends(require_waitlist_operator),
):
    """
    Lists paginated pending customer notices for the operator's organization.

    Args:
        request: The FastAPI request object
        limit: Maximum number of notices to return
        offset: Pagination offset for the result set
        operator: The authenticated operator and organization IDs

    Returns:
        dict: Paginated pending waitlist notices and result metadata
    """
    _, org_id = operator
    return await list_pending_waitlist_notices(
        org_id=org_id,
        limit=limit,
        offset=offset,
    )


# ==========================================
# ACTION ROUTES
# ==========================================


@router.post("/waitlist", status_code=201)
@limiter.limit("30/minute")
async def create_waitlist_entry_route(
    request: Request,
    payload: WaitlistEntryCreate,
    operator: tuple[int, int] = Depends(require_waitlist_operator),
):
    """
    Adds a customer to the waitlist for a professional and time slot.

    Args:
        request: The FastAPI request object
        payload: The waitlist entry creation schema
        operator: The authenticated operator and organization IDs

    Returns:
        dict: The newly created waitlist entry

    Raises:
        HTTPException: If entities are not found, do not belong to the organization, are inactive, or violate waitlist rules
    """
    user_id, org_id = operator

    professional = await search_professional_by_id(payload.professional_id)
    customer = await search_customer_by_id(payload.customer_id)

    if not professional or not customer:
        raise HTTPException(
            status_code=404,
            detail="Professional or customer not found.",
        )

    if (
        int(professional["organization_id"]) != org_id
        or int(customer["organization_id"]) != org_id
    ):
        raise HTTPException(
            status_code=403,
            detail="Professional or customer does not belong to your organization.",
        )

    if not professional.get("is_active") or not customer.get("is_active"):
        raise HTTPException(
            status_code=422,
            detail="Professional or customer is inactive.",
        )

    # Normalize start_at once at the API boundary (naive UTC, microseconds truncated)
    slot_start = normalize_start_at(payload.start_at)

    try:
        created_entry = await create_waitlist_entry(
            org_id=org_id,
            professional_id=payload.professional_id,
            start_at=slot_start,
            customer_id=payload.customer_id,
        )
    except SlotConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except WaitlistRuleError as exc:
        status_code = WAITLIST_ERROR_STATUS_MAP.get(exc.code)
        if status_code is None:
            raise RuntimeError(f"Unmapped WaitlistRuleError code: {exc.code}") from exc
        raise HTTPException(status_code=status_code, detail=str(exc)) from exc

    # ==== AUDIT LOGS ENTRY ====
    ip_address = get_ip_from_request(request)
    await log_action(
        organization_id=org_id,
        actor_user_id=user_id,
        action="CREATE",
        entity_type="WAITLIST_ENTRY",
        entity_id=created_entry["id"],
        old_values=None,
        new_values={
            "org_id": org_id,
            "professional_id": payload.professional_id,
            "customer_id": payload.customer_id,
            "start_at": slot_start.isoformat(),
            "status": created_entry["status"],
        },
        metadata={"source": "api", "version": API_VERSION},
        ip_address=ip_address,
    )

    logger.info(
        f"Waitlist entry created: id={created_entry['id']}, "
        f"org_id={org_id}, "
        f"professional_id={payload.professional_id}, "
        f"customer_id={payload.customer_id}, "
        f"start_at={slot_start.isoformat()}"
    )

    return created_entry


@router.post("/waitlist/{id}/remove", status_code=200)
@limiter.limit("30/minute")
async def remove_waitlist_entry_route(
    request: Request,
    id: int,
    operator: tuple[int, int] = Depends(require_waitlist_operator),
):
    """
    Manually removes an active in-queue waitlist entry.

    Args:
        request: The FastAPI request object
        id: The waitlist entry ID
        operator: The authenticated operator and organization IDs

    Returns:
        dict: The removed waitlist entry

    Raises:
        HTTPException: If the entry is not found or cannot be removed under the waitlist rules
    """
    user_id, org_id = operator

    try:
        removed_entry = await remove_waitlist_entry(entry_id=id, org_id=org_id)
    except SlotConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except WaitlistRuleError as exc:
        status_code = WAITLIST_ERROR_STATUS_MAP.get(exc.code)
        if status_code is None:
            raise RuntimeError(f"Unmapped WaitlistRuleError code: {exc.code}") from exc
        raise HTTPException(status_code=status_code, detail=str(exc)) from exc

    if removed_entry is None:
        raise HTTPException(
            status_code=404,
            detail="Waitlist entry not found.",
        )

    ip_address = get_ip_from_request(request)
    await log_action(
        organization_id=org_id,
        actor_user_id=user_id,
        action="REMOVE",
        entity_type="WAITLIST_ENTRY",
        entity_id=id,
        old_values={"status": "IN_QUEUE"},
        new_values={
            "status": removed_entry["status"],
            "exit_reason": removed_entry["exit_reason"],
        },
        metadata={"source": "api", "version": API_VERSION},
        ip_address=ip_address,
    )

    logger.info(
        f"Waitlist entry removed: id={id}, "
        f"org_id={org_id}, "
        f"exit_reason={removed_entry['exit_reason']}"
    )

    return removed_entry


@router.post("/waitlist/{id}/open", status_code=200)
@limiter.limit("60/minute")
async def open_waitlist_offer_route(
    request: Request,
    id: int,
    operator: tuple[int, int] = Depends(require_waitlist_operator),
):
    """
    Marks an offered waitlist entry as opened for the first time.

    Args:
        request: The FastAPI request object
        id: The waitlist entry ID
        operator: The authenticated operator and organization IDs

    Returns:
        dict: The current offered waitlist entry

    Raises:
        HTTPException: If the entry is not found or is not offered and unexpired
    """
    user_id, org_id = operator

    try:
        opened_entry = await mark_waitlist_offer_opened(
            entry_id=id,
            org_id=org_id,
        )
    except SlotConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except WaitlistRuleError as exc:
        status_code = WAITLIST_ERROR_STATUS_MAP.get(exc.code)
        if status_code is None:
            raise RuntimeError(f"Unmapped WaitlistRuleError code: {exc.code}") from exc
        raise HTTPException(status_code=status_code, detail=str(exc)) from exc

    if opened_entry is None:
        raise HTTPException(
            status_code=404,
            detail="Waitlist entry not found.",
        )

    logger.info(
        f"Waitlist offer opened: id={id}, "
        f"org_id={org_id}, "
        f"actor_user_id={user_id}, "
        f"viewed_at={opened_entry['viewed_at'].isoformat()}"
    )

    return opened_entry


@router.post("/waitlist/{id}/decline", status_code=200)
@limiter.limit("30/minute")
async def decline_waitlist_offer_route(
    request: Request,
    id: int,
    operator: tuple[int, int] = Depends(require_waitlist_operator),
):
    """
    Declines an active offer and increments the entry's attempt count.

    Args:
        request: The FastAPI request object
        id: The waitlist entry ID
        operator: The authenticated operator and organization IDs

    Returns:
        dict: The declined waitlist entry

    Raises:
        HTTPException: If the entry is not found or cannot be declined under the waitlist rules
    """
    user_id, org_id = operator

    try:
        result = await decline_waitlist_offer(entry_id=id, org_id=org_id)
    except SlotConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except WaitlistRuleError as exc:
        status_code = WAITLIST_ERROR_STATUS_MAP.get(exc.code)
        if status_code is None:
            raise RuntimeError(f"Unmapped WaitlistRuleError code: {exc.code}") from exc
        raise HTTPException(status_code=status_code, detail=str(exc)) from exc

    if result is None:
        raise HTTPException(
            status_code=404,
            detail="Waitlist entry not found.",
        )

    declined_entry, next_offered = result
    ip_address = get_ip_from_request(request)

    # Audit log for the declined entry
    await log_action(
        organization_id=org_id,
        actor_user_id=user_id,
        action="DECLINE",
        entity_type="WAITLIST_ENTRY",
        entity_id=id,
        old_values={"status": "OFFERED"},
        new_values={
            "status": declined_entry["status"],
            "attempts": declined_entry["attempts"],
            "exit_reason": declined_entry["exit_reason"],
        },
        metadata={"source": "api", "version": API_VERSION},
        ip_address=ip_address,
    )

    # Audit log if a subsequent eligible entry immediately received the offer
    if next_offered is not None:
        await log_action(
            organization_id=org_id,
            actor_user_id=user_id,
            action="OFFER",
            entity_type="WAITLIST_ENTRY",
            entity_id=next_offered["id"],
            old_values={"status": "IN_QUEUE"},
            new_values={
                "status": next_offered["status"],
                "expires_at": next_offered["expires_at"].isoformat(),
            },
            metadata={
                "source": "api",
                "trigger": "offer_declined",
                "declined_entry_id": id,
                "version": API_VERSION,
            },
            ip_address=ip_address,
        )

    logger.info(
        f"Waitlist offer declined: id={id}, "
        f"org_id={org_id}, "
        f"new_status={declined_entry['status']}, "
        f"next_offered_id={next_offered['id'] if next_offered else None}"
    )

    return declined_entry


@router.post("/waitlist/{id}/confirm", status_code=201)
@limiter.limit("30/minute")
async def confirm_waitlist_offer_route(
    request: Request,
    response: Response,
    id: int,
    payload: WaitlistOfferConfirm,
    operator: tuple[int, int] = Depends(require_waitlist_operator),
):
    """
    Confirms an offered waitlist entry and creates the appointment.

    Args:
        request: The FastAPI request object
        response: The FastAPI response object used for idempotent retry status
        id: The waitlist entry ID
        payload: The offer confirmation schema
        operator: The authenticated operator and organization IDs

    Returns:
        dict: The confirmed entry and created or existing appointment

    Raises:
        HTTPException: If the entry or procedure is not found, the procedure is inaccessible or inactive, or the offer cannot be confirmed
    """
    user_id, org_id = operator

    existing_entry = await get_waitlist_entry_by_id_and_org(entry_id=id, org_id=org_id)
    if existing_entry is None:
        raise HTTPException(
            status_code=404,
            detail="Waitlist entry not found.",
        )

    procedure = await search_procedure_by_id(payload.procedure_id)
    if not procedure:
        raise HTTPException(
            status_code=404,
            detail="Procedure not found.",
        )

    if int(procedure["organization_id"]) != org_id:
        raise HTTPException(
            status_code=403,
            detail="Procedure does not belong to your organization.",
        )

    if not bool(procedure.get("is_active")):
        raise HTTPException(
            status_code=422,
            detail="Procedure is inactive.",
        )

    try:
        result = await confirm_waitlist_offer(
            entry_id=id,
            org_id=org_id,
            procedure_id=payload.procedure_id,
            duration_minutes=int(procedure["duration_minutes"]),
            notes=payload.notes,
        )
    except SlotConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except WaitlistRuleError as exc:
        status_code = WAITLIST_ERROR_STATUS_MAP.get(exc.code)
        if status_code is None:
            raise RuntimeError(f"Unmapped WaitlistRuleError code: {exc.code}") from exc
        raise HTTPException(status_code=status_code, detail=str(exc)) from exc

    if result is None:
        raise HTTPException(
            status_code=404,
            detail="Waitlist entry not found.",
        )

    confirmed_entry = result["entry"]
    appointment = result["appointment"]

    if result["already_confirmed"]:
        response.status_code = 200
    else:
        ip_address = get_ip_from_request(request)

        # Audit log for the created appointment
        await log_action(
            organization_id=org_id,
            actor_user_id=user_id,
            action="CREATE",
            entity_type="APPOINTMENT",
            entity_id=appointment["id"],
            old_values=None,
            new_values={
                "organization_id": org_id,
                "customer_id": appointment["customer_id"],
                "professional_id": appointment["professional_id"],
                "procedure_id": appointment["procedure_id"],
                "start_at": appointment["start_at"].isoformat(),
                "status": appointment["status"],
            },
            metadata={
                "source": "api",
                "trigger": "waitlist_confirmed",
                "version": API_VERSION,
            },
            ip_address=ip_address,
        )

        # Audit log for the confirmed waitlist entry
        await log_action(
            organization_id=org_id,
            actor_user_id=user_id,
            action="CONFIRM",
            entity_type="WAITLIST_ENTRY",
            entity_id=id,
            old_values={"status": "OFFERED"},
            new_values={
                "status": confirmed_entry["status"],
                "appointment_id": appointment["id"],
            },
            metadata={"source": "api", "version": API_VERSION},
            ip_address=ip_address,
        )

        logger.info(
            f"Waitlist offer confirmed: waitlist_entry_id={id}, "
            f"appointment_id={appointment['id']}, "
            f"org_id={org_id}"
        )

    return {
        "entry": confirmed_entry,
        "appointment": appointment,
    }


@router.post("/waitlist/{id}/notify", status_code=200)
@limiter.limit("60/minute")
async def mark_waitlist_notice_sent_route(
    request: Request,
    id: int,
    operator: tuple[int, int] = Depends(require_waitlist_operator),
):
    """
    Idempotently marks a closed or cancelled waitlist entry as notified.

    Args:
        request: The FastAPI request object
        id: The waitlist entry ID
        operator: The authenticated operator and organization IDs

    Returns:
        dict: The updated waitlist entry

    Raises:
        HTTPException: If the entry is not found or does not qualify for customer notification
    """
    user_id, org_id = operator

    try:
        notified_entry = await mark_waitlist_notice_sent(
            entry_id=id,
            org_id=org_id,
        )
    except SlotConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except WaitlistRuleError as exc:
        status_code = WAITLIST_ERROR_STATUS_MAP.get(exc.code)
        if status_code is None:
            raise RuntimeError(f"Unmapped WaitlistRuleError code: {exc.code}") from exc
        raise HTTPException(status_code=status_code, detail=str(exc)) from exc

    if notified_entry is None:
        raise HTTPException(
            status_code=404,
            detail="Waitlist entry not found.",
        )

    logger.info(
        "Waitlist notice marked as sent: id=%s, org_id=%s, actor_user_id=%s",
        id,
        org_id,
        user_id,
    )

    return notified_entry
