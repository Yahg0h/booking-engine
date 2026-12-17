"""
Routes for managing waitlist entries.
"""
import logging
from datetime import UTC

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from app.api.v1.middleware.rate_limiter import limiter
from app.api.v1.schemas.schemas import WaitlistEntryCreate, WaitlistOfferConfirm
from app.api.v1.services.audit_service import get_ip_from_request, log_action
from app.api.v1.services.auth_service import verify_user_token
from app.api.v1.services.customer_service import search_customer_by_id
from app.api.v1.services.procedure_service import search_procedure_by_id
from app.api.v1.services.professional_service import search_professional_by_id
from app.api.v1.services.user_service import search_user_by_id
from app.api.v1.services.waitlist_rules import WaitlistRuleError
from app.api.v1.services.waitlist_service import (
    confirm_waitlist_offer,
    create_waitlist_entry,
    decline_waitlist_offer,
    get_waitlist_entry_by_id_and_org,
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
}


async def require_waitlist_operator(
    user_id: int = Depends(verify_user_token),
) -> tuple[int, int]:
    """
    FastAPI dependency enforcing that only active OWNER or STAFF users
    belonging to an organization can operate the waitlist (ROOT is forbidden).
    Returns (user_id, org_id).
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


@router.post("/waitlist", status_code=201)
@limiter.limit("30/minute")
async def create_waitlist_entry_route(
    request: Request,
    payload: WaitlistEntryCreate,
    operator: tuple[int, int] = Depends(require_waitlist_operator),
):
    """
    Adds a customer to the waitlist for a specific professional and time slot.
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

    # Convert timezone-aware start_at to UTC-naive (project MySQL DATETIME convention)
    slot_start = payload.start_at.astimezone(UTC).replace(tzinfo=None)

    try:
        created_entry = await create_waitlist_entry(
            org_id=org_id,
            professional_id=payload.professional_id,
            start_at=slot_start,
            customer_id=payload.customer_id,
        )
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
    Manually removes an IN_QUEUE waitlist entry.
    """
    user_id, org_id = operator

    try:
        removed_entry = await remove_waitlist_entry(entry_id=id, org_id=org_id)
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
    Marks an OFFERED waitlist entry as viewed (sets viewed_at on first open;
    subsequent opens preserve the original viewed_at and return 200).
    """
    user_id, org_id = operator

    try:
        opened_entry = await mark_waitlist_offer_opened(
            entry_id=id,
            org_id=org_id,
        )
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
    Declines an active OFFERED waitlist entry on behalf of the customer.
    Increments attempts, transitions the entry according to max_attempts, and
    immediately offers the slot to the next eligible customer if available.
    """
    user_id, org_id = operator

    try:
        result = await decline_waitlist_offer(entry_id=id, org_id=org_id)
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
    Confirms an active OFFERED waitlist entry, creating the appointment and
    closing all other active entries for the slot in a single transaction.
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
            metadata={"source": "api", "trigger": "waitlist_confirmed", "version": API_VERSION},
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