from collections.abc import Sequence
from datetime import datetime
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