from collections.abc import Sequence
from datetime import datetime, timedelta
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