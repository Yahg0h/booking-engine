"""
Pure domain rules for selecting waitlist entries and validating waitlist transitions.
"""

from collections.abc import Sequence
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any


def select_next_eligible_entry(
    entries: Sequence[dict[str, Any]],
    now: datetime,
) -> dict[str, Any] | None:
    """
    Selects the next eligible waitlist entry for a single slot.

    Args:
        entries: The waitlist entries associated with the slot
        now: The current datetime used to evaluate cooldowns and offer eligibility

    Returns:
        dict[str, Any] | None: The oldest eligible entry, or None when the slot is locked or unavailable
    """
    if any(entry.get("status") == "OFFERED" for entry in entries):
        return None

    eligible = [
        entry
        for entry in entries
        if entry.get("status") == "IN_QUEUE"
        and (entry.get("next_offer_at") is None or entry["next_offer_at"] <= now)
    ]

    if not eligible:
        return None

    return min(eligible, key=lambda e: (e["joined_at"], e["id"]))


def resolve_offer_expiration(
    entry: dict[str, Any],
    *,
    was_viewed: bool,
    max_attempts: int,
    cooldown_minutes: int,
    now: datetime,
) -> dict[str, Any]:
    """
    Resolves the state of an expired or rejected offer.

    Args:
        entry: The current waitlist entry
        was_viewed: Whether the customer opened the offer before its expiration
        max_attempts: The configured limit for viewed or unseen offer expirations
        cooldown_minutes: The cooldown duration before the entry can receive another offer
        now: The datetime used to recalculate queue and expiration fields

    Returns:
        dict[str, Any]: Updated waitlist fields for cancellation or return to the in-queue state
    """
    attempts = entry["attempts"]
    unseen_expirations = entry["unseen_expirations"]

    if was_viewed:
        attempts += 1
        reached_limit = attempts >= max_attempts
        exit_reason = "MAX_ATTEMPTS_REACHED"
    else:
        unseen_expirations += 1
        reached_limit = unseen_expirations >= max_attempts
        exit_reason = "MAX_UNVIEWED_REACHED"

    if reached_limit:
        return {
            "status": "CANCELLED",
            "attempts": attempts,
            "unseen_expirations": unseen_expirations,
            "exit_reason": exit_reason,
            "joined_at": entry["joined_at"],
            "expires_at": None,
            "next_offer_at": None,
            "viewed_at": entry.get("viewed_at"),
        }

    return {
        "status": "IN_QUEUE",
        "attempts": attempts,
        "unseen_expirations": unseen_expirations,
        "exit_reason": None,
        "joined_at": now,
        "expires_at": None,
        "next_offer_at": now + timedelta(minutes=cooldown_minutes),
        "viewed_at": None,
    }


class SlotState(StrEnum):
    """Represents the possible states of an appointment slot."""

    FREE = "FREE"
    BLOCKED = "BLOCKED"
    OFFERED = "OFFERED"
    CONFIRMED = "CONFIRMED"
    CANCELLED = "CANCELLED"


def resolve_slot_status(
    entries: Sequence[dict[str, Any]],
    *,
    has_appointment: bool = False,
    schedule_cancelled: bool = False,
) -> SlotState:
    """
    Determines the status of a single appointment slot.

    Args:
        entries: The waitlist entries associated with the slot
        has_appointment: Whether an active appointment already occupies the slot
        schedule_cancelled: Whether an accepted blackout cancels the schedule window

    Returns:
        SlotState: The resolved slot state
    """
    if schedule_cancelled:
        return SlotState.CANCELLED

    if has_appointment:
        return SlotState.CONFIRMED

    if any(entry.get("status") == "OFFERED" for entry in entries):
        return SlotState.OFFERED

    if any(entry.get("status") == "IN_QUEUE" for entry in entries):
        return SlotState.BLOCKED

    return SlotState.FREE


class WaitlistRuleError(ValueError):
    """
    Domain validation error carrying an explicit code for HTTP response mapping.

    Args:
        code: The stable waitlist rule error code
        message: A human-readable explanation of the validation failure
    """

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def build_new_waitlist_entry(
    *,
    org_id: int,
    professional_id: int,
    start_at: datetime,
    customer_id: int,
    slot_status: SlotState,
    customer_has_active_appointment: bool,
    customer_entries_in_slot: Sequence[dict[str, Any]],
    now: datetime,
) -> dict[str, Any]:
    """
    Validates waitlist entry conditions and builds the initial entry payload.

    Args:
        org_id: The organization ID that owns the entry
        professional_id: The professional associated with the slot
        start_at: The appointment slot start datetime
        customer_id: The customer requesting to join the waitlist
        slot_status: The resolved status of the appointment slot
        customer_has_active_appointment: Whether the customer already has an appointment in the slot
        customer_entries_in_slot: Active and historical entries for this customer in the slot
        now: The datetime assigned to the new queue entry

    Returns:
        dict[str, Any]: The fields used to insert a new in-queue waitlist entry

    Raises:
        WaitlistRuleError: If the slot is cancelled or free, or the customer already has a booking or active entry
    """
    if slot_status == SlotState.CANCELLED:
        raise WaitlistRuleError("SLOT_CANCELLED", "Appointment cancelled.")

    if slot_status == SlotState.FREE:
        raise WaitlistRuleError(
            "SLOT_IS_FREE",
            "The time slot is available; book your appointment directly, without having to join a queue.",
        )

    if customer_has_active_appointment:
        raise WaitlistRuleError(
            "CUSTOMER_ALREADY_BOOKED",
            "Customer already has an appointment scheduled for this time slot.",
        )

    has_active_entry = any(
        entry.get("status") in {"IN_QUEUE", "OFFERED"}
        for entry in customer_entries_in_slot
    )
    if has_active_entry:
        raise WaitlistRuleError(
            "DUPLICATE_ACTIVE_ENTRY",
            "Customer already has an active entry for this time slot.",
        )

    return {
        "org_id": org_id,
        "professional_id": professional_id,
        "start_at": start_at,
        "customer_id": customer_id,
        "status": "IN_QUEUE",
        "joined_at": now,
        "expires_at": None,
        "viewed_at": None,
        "attempts": 0,
        "unseen_expirations": 0,
        "next_offer_at": None,
        "notified_at": None,
        "exit_reason": None,
    }


def build_waitlist_entry_removal(
    entry: dict[str, Any],
) -> dict[str, Any]:
    """
    Validates manual removal and builds the cancelled-entry payload.

    Args:
        entry: The waitlist entry to remove

    Returns:
        dict[str, Any]: Updated fields for an entry removed by the organization

    Raises:
        WaitlistRuleError: If the entry currently has an offer or is no longer in the active queue
    """
    status = entry.get("status")

    if status == "OFFERED":
        raise WaitlistRuleError(
            "ENTRY_CURRENTLY_OFFERED",
            "This entry has an active offer and cannot be removed directly; please decline the offer first.",
        )

    if status != "IN_QUEUE":
        raise WaitlistRuleError(
            "ENTRY_NOT_IN_QUEUE",
            "The entry is no longer active in the queue.",
        )

    return {
        "status": "CANCELLED",
        "exit_reason": "REMOVED_BY_ORGANIZATION",
        "expires_at": None,
        "next_offer_at": None,
    }


def build_waitlist_offer(
    entry: dict[str, Any],
    *,
    offer_minutes: int,
    now: datetime,
) -> dict[str, Any]:
    """
    Builds the payload for offering a slot to an eligible waitlist entry.

    Args:
        entry: The waitlist entry receiving the offer
        offer_minutes: The offer expiration duration in minutes
        now: The datetime used to calculate the expiration timestamp

    Returns:
        dict[str, Any]: Updated fields for an active offered entry

    Raises:
        WaitlistRuleError: If the entry is not currently in the in-queue state
    """
    if entry.get("status") != "IN_QUEUE":
        raise WaitlistRuleError(
            "ENTRY_NOT_IN_QUEUE",
            "Only IN_QUEUE entries can receive an offer.",
        )

    return {
        "status": "OFFERED",
        "expires_at": now + timedelta(minutes=offer_minutes),
        "viewed_at": None,
    }


def validate_offer_confirmation(
    entry: dict[str, Any],
    *,
    schedule_cancelled: bool,
    slot_has_active_appointment: bool,
    now: datetime,
) -> dict[str, Any]:
    """
    Validates offer confirmation and builds the winning-entry payload.

    Args:
        entry: The waitlist entry being confirmed
        schedule_cancelled: Whether the appointment schedule window was cancelled
        slot_has_active_appointment: Whether the slot was already filled by another appointment
        now: The current datetime used to validate offer expiration

    Returns:
        dict[str, Any]: Updated fields for a confirmed waitlist entry

    Raises:
        WaitlistRuleError: If the slot or offer is invalid, expired, or already filled
    """
    if (
        entry.get("status") == "CANCELLED"
        and entry.get("exit_reason") == "SCHEDULE_CANCELLED"
    ):
        raise WaitlistRuleError("SLOT_CANCELLED", "Appointment cancelled.")

    if entry.get("status") != "OFFERED":
        raise WaitlistRuleError(
            "CONFIRM_ENTRY_NOT_OFFERED",
            "This offer is no longer available for confirmation.",
        )

    expires_at = entry.get("expires_at")
    if expires_at is not None and expires_at <= now:
        raise WaitlistRuleError(
            "CONFIRM_OFFER_EXPIRED",
            "This offer has already expired.",
        )

    if schedule_cancelled:
        raise WaitlistRuleError("SLOT_CANCELLED", "Appointment cancelled.")

    if slot_has_active_appointment:
        raise WaitlistRuleError(
            "SLOT_ALREADY_BOOKED",
            "This time slot has already been filled by another appointment.",
        )

    return {
        "status": "CONFIRMED",
        "exit_reason": "CONFIRMED",
        "expires_at": None,
        "next_offer_at": None,
    }


NOTIFIABLE_EXIT_REASONS: frozenset[str] = frozenset(
    {
        "SLOT_BOOKED",
        "SCHEDULE_CANCELLED",
        "MAX_ATTEMPTS_REACHED",
        "MAX_UNVIEWED_REACHED",
    }
)


def compute_offer_seconds_remaining(expires_at: datetime, now: datetime) -> int:
    """
    Calculates the remaining seconds for an active waitlist offer.

    Args:
        expires_at: The offer expiration datetime
        now: The current datetime

    Returns:
        int: Remaining offer seconds, clamped to zero or greater
    """
    return max(0, int((expires_at - now).total_seconds()))


def compute_queue_positions(
    entries: Sequence[dict[str, Any]],
    now: datetime,
) -> list[dict[str, Any]]:
    """
    Computes deterministic queue positions for one appointment slot.

    Args:
        entries: The slot's waitlist entries
        now: The current datetime used to determine whether entries are in cooldown

    Returns:
        list[dict[str, Any]]: In-queue entries ordered by join time with position and cooldown fields
    """
    in_queue = [e for e in entries if e.get("status") == "IN_QUEUE"]
    ordered = sorted(in_queue, key=lambda e: (e["joined_at"], e["id"]))

    result: list[dict[str, Any]] = []
    for idx, entry in enumerate(ordered, start=1):
        next_offer_at = entry.get("next_offer_at")
        in_cooldown = next_offer_at is not None and next_offer_at > now
        result.append(
            {
                **entry,
                "position": idx,
                "in_cooldown": in_cooldown,
            }
        )
    return result


def validate_waitlist_notice_mark(entry: dict[str, Any]) -> None:
    """
    Validates that a closed or cancelled entry can be marked as notified.

    Args:
        entry: The waitlist entry to validate

    Returns:
        None: The entry is valid and no value is returned

    Raises:
        WaitlistRuleError: If the entry status or exit reason is not notifiable
    """
    status = entry.get("status")
    exit_reason = entry.get("exit_reason")
    if (
        status not in {"CLOSED", "CANCELLED"}
        or exit_reason not in NOTIFIABLE_EXIT_REASONS
    ):
        raise WaitlistRuleError(
            "ENTRY_NOT_NOTIFIABLE",
            "This waitlist entry does not qualify for customer notification.",
        )
