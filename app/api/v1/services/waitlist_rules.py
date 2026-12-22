from collections.abc import Sequence
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any


def select_next_eligible_entry(
    entries: Sequence[dict[str, Any]],
    now: datetime,
) -> dict[str, Any] | None:
    """
    Pure rule to pick the next eligible waitlist entry for a single slot.

    Rules:
    - If there is already an entry with status == 'OFFERED', the slot is locked
      and no new entry can be selected (returns None).
    - Eligible entries must have status == 'IN_QUEUE' and
      (next_offer_at is None or next_offer_at <= now).
    - Ordered by joined_at ASC, tie-broken by id ASC.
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
    Pure rule that decides the outcome when an active offer expires (or is rejected).

    Rules:
    - If was_viewed is True: attempts += 1 and checks attempts >= max_attempts -> MAX_ATTEMPTS_REACHED.
    - If was_viewed is False: unseen_expirations += 1 and checks unseen_expirations >= max_attempts -> MAX_UNVIEWED_REACHED.
    - Only the counter that changed is evaluated against max_attempts.
    - When returning to IN_QUEUE: resets viewed_at=None, expires_at=None, sets joined_at=now
      and next_offer_at=now + timedelta(minutes=cooldown_minutes).
    - When CANCELLED: sets expires_at=None, next_offer_at=None, and preserves original
      joined_at and viewed_at for historical audit.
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
    Pure rule to determine the status of a single slot.

    Precedence order:
    1. CANCELLED: schedule_cancelled is True
    2. CONFIRMED: has_appointment is True
    3. OFFERED: at least one entry has status == 'OFFERED' (even if expired)
    4. BLOCKED: at least one entry has status == 'IN_QUEUE' (eligible or in cooldown)
    5. FREE: no active queue entries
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
    """Domain validation error carrying an explicit error code for HTTP mapping."""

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
    Pure rule that validates entry into a waitlist slot (Section 4) and builds
    the initial row payload.

    Precedence order:
    1. Slot CANCELLED -> raises WaitlistRuleError('SLOT_CANCELLED') -> HTTP 422
    2. Customer already has active appointment in slot -> raises WaitlistRuleError('CUSTOMER_ALREADY_BOOKED') -> HTTP 409
    3. Customer already has active entry (IN_QUEUE or OFFERED) -> raises WaitlistRuleError('DUPLICATE_ACTIVE_ENTRY') -> HTTP 409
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
    Pure rule that validates manual removal of a waitlist entry (Items 4.2 and 4.3, Section 7).

    Rules:
    - Only entries with status == 'IN_QUEUE' can be manually removed.
    - If status == 'OFFERED' -> raises WaitlistRuleError('ENTRY_CURRENTLY_OFFERED') -> HTTP 422.
    - If status is already terminal (CLOSED, CANCELLED, CONFIRMED) -> raises
      WaitlistRuleError('ENTRY_NOT_IN_QUEUE') -> HTTP 409.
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
    Pure rule that builds the update payload to transition an eligible IN_QUEUE
    entry into an active OFFERED state.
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
    Pure rule that validates confirming an OFFERED waitlist entry.

    Returns the update payload for the winning entry on success, or raises WaitlistRuleError:
    - status != 'OFFERED' -> CONFIRM_ENTRY_NOT_OFFERED (HTTP 422)
    - expires_at <= now -> CONFIRM_OFFER_EXPIRED (HTTP 422)
    - schedule_cancelled -> SLOT_CANCELLED (HTTP 422)
    - slot_has_active_appointment -> SLOT_ALREADY_BOOKED (HTTP 409)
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

NOTIFIABLE_EXIT_REASONS: frozenset[str] = frozenset({
    "SLOT_BOOKED",
    "SCHEDULE_CANCELLED",
    "MAX_ATTEMPTS_REACHED",
    "MAX_UNVIEWED_REACHED",
})


def compute_offer_seconds_remaining(expires_at: datetime, now: datetime) -> int:
    """
    Pure rule returning remaining seconds for an active offer (>= 0).
    """
    return max(0, int((expires_at - now).total_seconds()))


def compute_queue_positions(
    entries: Sequence[dict[str, Any]],
    now: datetime,
) -> list[dict[str, Any]]:
    """
    Pure rule for a single slot's queue entries.
    Filters strictly to status == 'IN_QUEUE', sorts deterministically by
    (joined_at ASC, id ASC), and attaches 1-based `position` and `in_cooldown`.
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
    Pure rule validating that an entry can be marked as notified.
    Raises WaitlistRuleError('ENTRY_NOT_NOTIFIABLE') if status or exit_reason is invalid.
    """
    status = entry.get("status")
    exit_reason = entry.get("exit_reason")
    if status not in {"CLOSED", "CANCELLED"} or exit_reason not in NOTIFIABLE_EXIT_REASONS:
        raise WaitlistRuleError(
            "ENTRY_NOT_NOTIFIABLE",
            "This waitlist entry does not qualify for customer notification.",
        )
