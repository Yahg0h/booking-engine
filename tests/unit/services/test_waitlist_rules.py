from datetime import datetime, timedelta

import pytest

from app.api.v1.services.waitlist_rules import (
    SlotState,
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

# ==========================================
# Tests for 'select_next_eligible_entry'
# ==========================================


def test_select_next_eligible_empty_queue():
    now = datetime(2026, 12, 15, 10, 0, 0)
    assert select_next_eligible_entry([], now) is None


def test_select_next_eligible_all_in_cooldown():
    now = datetime(2026, 12, 15, 10, 0, 0)
    entries = [
        {
            "id": 1,
            "status": "IN_QUEUE",
            "joined_at": now - timedelta(minutes=10),
            "next_offer_at": now + timedelta(minutes=1),
        },
        {
            "id": 2,
            "status": "IN_QUEUE",
            "joined_at": now - timedelta(minutes=5),
            "next_offer_at": now + timedelta(seconds=10),
        },
    ]
    assert select_next_eligible_entry(entries, now) is None


def test_select_next_eligible_skips_cooldown_and_picks_next():
    now = datetime(2026, 12, 15, 10, 0, 0)
    entries = [
        {
            "id": 1,
            "status": "IN_QUEUE",
            "joined_at": now - timedelta(minutes=20),
            "next_offer_at": now + timedelta(seconds=30),
        },
        {
            "id": 2,
            "status": "IN_QUEUE",
            "joined_at": now - timedelta(minutes=10),
            "next_offer_at": None,
        },
    ]
    selected = select_next_eligible_entry(entries, now)
    assert selected is not None
    assert selected["id"] == 2


def test_select_next_eligible_ignores_non_in_queue_statuses():
    now = datetime(2026, 12, 15, 10, 0, 0)
    entries = [
        {
            "id": 1,
            "status": "CLOSED",
            "joined_at": now - timedelta(minutes=30),
            "next_offer_at": None,
        },
        {
            "id": 2,
            "status": "CANCELLED",
            "joined_at": now - timedelta(minutes=25),
            "next_offer_at": None,
        },
        {
            "id": 3,
            "status": "CONFIRMED",
            "joined_at": now - timedelta(minutes=20),
            "next_offer_at": None,
        },
        {
            "id": 4,
            "status": "IN_QUEUE",
            "joined_at": now - timedelta(minutes=5),
            "next_offer_at": None,
        },
    ]
    selected = select_next_eligible_entry(entries, now)
    assert selected is not None
    assert selected["id"] == 4


def test_select_next_eligible_tie_breaker_by_id():
    now = datetime(2026, 12, 15, 10, 0, 0)
    same_joined_at = now - timedelta(minutes=10)
    entries = [
        {
            "id": 12,
            "status": "IN_QUEUE",
            "joined_at": same_joined_at,
            "next_offer_at": None,
        },
        {
            "id": 8,
            "status": "IN_QUEUE",
            "joined_at": same_joined_at,
            "next_offer_at": None,
        },
    ]
    selected = select_next_eligible_entry(entries, now)
    assert selected is not None
    assert selected["id"] == 8


def test_select_next_eligible_returns_none_when_offered_entry_exists():
    now = datetime(2026, 12, 15, 10, 0, 0)
    entries = [
        {
            "id": 1,
            "status": "OFFERED",
            "joined_at": now - timedelta(minutes=15),
            "expires_at": now + timedelta(minutes=5),
            "next_offer_at": None,
        },
        {
            "id": 2,
            "status": "IN_QUEUE",
            "joined_at": now - timedelta(minutes=10),
            "next_offer_at": None,
        },
    ]
    assert select_next_eligible_entry(entries, now) is None


def test_select_next_eligible_returns_none_when_expired_offered_not_yet_processed():
    now = datetime(2026, 12, 15, 10, 0, 0)
    entries = [
        {
            "id": 1,
            "status": "OFFERED",
            "joined_at": now - timedelta(minutes=20),
            "expires_at": now - timedelta(minutes=1),
            "next_offer_at": None,
        },
        {
            "id": 2,
            "status": "IN_QUEUE",
            "joined_at": now - timedelta(minutes=10),
            "next_offer_at": None,
        },
    ]
    assert select_next_eligible_entry(entries, now) is None


def test_select_next_eligible_exact_cooldown_boundary():
    now = datetime(2026, 12, 15, 10, 0, 0)
    entries = [
        {
            "id": 1,
            "status": "IN_QUEUE",
            "joined_at": now - timedelta(minutes=10),
            "next_offer_at": now,
        },
    ]
    selected = select_next_eligible_entry(entries, now)
    assert selected is not None
    assert selected["id"] == 1


def test_select_next_eligible_one_second_before_cooldown_ends():
    now = datetime(2026, 12, 15, 10, 0, 0)
    entries = [
        {
            "id": 1,
            "status": "IN_QUEUE",
            "joined_at": now - timedelta(minutes=10),
            "next_offer_at": now + timedelta(seconds=1),
        },
    ]
    assert select_next_eligible_entry(entries, now) is None


# ==========================================
# Tests for 'resolve_offer_expiration'
# ==========================================


def test_resolve_expiration_viewed_below_limit_returns_to_queue():
    original_joined = datetime(2026, 12, 15, 9, 0, 0)
    viewed_at = datetime(2026, 12, 15, 9, 5, 0)
    now = datetime(2026, 12, 15, 10, 0, 0)
    entry = {
        "id": 1,
        "status": "OFFERED",
        "joined_at": original_joined,
        "expires_at": now - timedelta(seconds=1),
        "viewed_at": viewed_at,
        "attempts": 0,
        "unseen_expirations": 1,
    }

    result = resolve_offer_expiration(
        entry,
        was_viewed=True,
        max_attempts=3,
        cooldown_minutes=2,
        now=now,
    )

    assert result == {
        "status": "IN_QUEUE",
        "attempts": 1,
        "unseen_expirations": 1,
        "exit_reason": None,
        "joined_at": now,
        "expires_at": None,
        "next_offer_at": now + timedelta(minutes=2),
        "viewed_at": None,
    }


def test_resolve_expiration_unviewed_below_limit_increments_only_unseen():
    original_joined = datetime(2026, 12, 15, 9, 0, 0)
    now = datetime(2026, 12, 15, 10, 0, 0)
    entry = {
        "id": 1,
        "status": "OFFERED",
        "joined_at": original_joined,
        "expires_at": now - timedelta(seconds=1),
        "viewed_at": None,
        "attempts": 1,
        "unseen_expirations": 0,
    }

    result = resolve_offer_expiration(
        entry,
        was_viewed=False,
        max_attempts=3,
        cooldown_minutes=5,
        now=now,
    )

    assert result == {
        "status": "IN_QUEUE",
        "attempts": 1,
        "unseen_expirations": 1,
        "exit_reason": None,
        "joined_at": now,
        "expires_at": None,
        "next_offer_at": now + timedelta(minutes=5),
        "viewed_at": None,
    }


@pytest.mark.parametrize("max_attempts", [1, 3])
def test_resolve_expiration_viewed_reaches_limit_cancels(max_attempts):
    original_joined = datetime(2026, 12, 15, 9, 0, 0)
    viewed_at = datetime(2026, 12, 15, 9, 10, 0)
    now = datetime(2026, 12, 15, 10, 0, 0)
    entry = {
        "id": 1,
        "status": "OFFERED",
        "joined_at": original_joined,
        "expires_at": now - timedelta(seconds=1),
        "viewed_at": viewed_at,
        "attempts": max_attempts - 1,
        "unseen_expirations": 0,
    }

    result = resolve_offer_expiration(
        entry,
        was_viewed=True,
        max_attempts=max_attempts,
        cooldown_minutes=2,
        now=now,
    )

    assert result == {
        "status": "CANCELLED",
        "attempts": max_attempts,
        "unseen_expirations": 0,
        "exit_reason": "MAX_ATTEMPTS_REACHED",
        "joined_at": original_joined,
        "expires_at": None,
        "next_offer_at": None,
        "viewed_at": viewed_at,
    }


@pytest.mark.parametrize("max_attempts", [1, 3])
def test_resolve_expiration_unviewed_reaches_limit_cancels(max_attempts):
    original_joined = datetime(2026, 12, 15, 9, 0, 0)
    now = datetime(2026, 12, 15, 10, 0, 0)
    entry = {
        "id": 1,
        "status": "OFFERED",
        "joined_at": original_joined,
        "expires_at": now - timedelta(seconds=1),
        "viewed_at": None,
        "attempts": 0,
        "unseen_expirations": max_attempts - 1,
    }

    result = resolve_offer_expiration(
        entry,
        was_viewed=False,
        max_attempts=max_attempts,
        cooldown_minutes=2,
        now=now,
    )

    assert result == {
        "status": "CANCELLED",
        "attempts": 0,
        "unseen_expirations": max_attempts,
        "exit_reason": "MAX_UNVIEWED_REACHED",
        "joined_at": original_joined,
        "expires_at": None,
        "next_offer_at": None,
        "viewed_at": None,
    }


def test_resolve_expiration_viewed_already_at_limit_ignores_legacy_unseen_overflow():
    """
    was_viewed=True with attempts already at limit must exit with MAX_ATTEMPTS_REACHED,
    even if unseen_expirations is above the limit due to legacy/corrupt data.
    """
    original_joined = datetime(2026, 12, 15, 9, 0, 0)
    viewed_at = datetime(2026, 12, 15, 9, 10, 0)
    now = datetime(2026, 12, 15, 10, 0, 0)
    entry = {
        "id": 1,
        "status": "OFFERED",
        "joined_at": original_joined,
        "expires_at": now - timedelta(seconds=1),
        "viewed_at": viewed_at,
        "attempts": 3,
        "unseen_expirations": 99,
    }

    result = resolve_offer_expiration(
        entry,
        was_viewed=True,
        max_attempts=3,
        cooldown_minutes=2,
        now=now,
    )

    assert result["status"] == "CANCELLED"
    assert result["attempts"] == 4
    assert result["unseen_expirations"] == 99
    assert result["exit_reason"] == "MAX_ATTEMPTS_REACHED"
    assert result["expires_at"] is None


def test_resolve_expiration_unviewed_does_not_cancel_when_other_counter_is_at_limit():
    """
    was_viewed=False with attempts already at limit must NOT cancel based on attempts,
    because only unseen_expirations changed in this transition.
    """
    original_joined = datetime(2026, 12, 15, 9, 0, 0)
    now = datetime(2026, 12, 15, 10, 0, 0)
    entry = {
        "id": 1,
        "status": "OFFERED",
        "joined_at": original_joined,
        "expires_at": now - timedelta(seconds=1),
        "viewed_at": None,
        "attempts": 3,
        "unseen_expirations": 0,
    }

    result = resolve_offer_expiration(
        entry,
        was_viewed=False,
        max_attempts=3,
        cooldown_minutes=2,
        now=now,
    )

    assert result["status"] == "IN_QUEUE"
    assert result["attempts"] == 3
    assert result["unseen_expirations"] == 1
    assert result["exit_reason"] is None
    assert result["joined_at"] == now
    assert result["next_offer_at"] == now + timedelta(minutes=2)
    assert result["expires_at"] is None
    assert result["viewed_at"] is None


# ==========================================
# Rejection focused-tests (reuses resolve_offer_expiration with was_viewed=True)
# ==========================================


def test_rejection_counts_as_attempt_even_when_viewed_at_is_none():
    """
    A rejection counts as an attempt (was_viewed=True) even if
    viewed_at is None, returning to IN_QUEUE when below max_attempts.
    """
    original_joined = datetime(2026, 12, 15, 9, 0, 0)
    now = datetime(2026, 12, 15, 10, 0, 0)
    entry = {
        "id": 1,
        "status": "OFFERED",
        "joined_at": original_joined,
        "expires_at": now + timedelta(minutes=10),
        "viewed_at": None,
        "attempts": 0,
        "unseen_expirations": 0,
    }

    result = resolve_offer_expiration(
        entry,
        was_viewed=True,
        max_attempts=3,
        cooldown_minutes=2,
        now=now,
    )

    assert result["status"] == "IN_QUEUE"
    assert result["attempts"] == 1
    assert result["unseen_expirations"] == 0
    assert result["joined_at"] == now
    assert result["next_offer_at"] == now + timedelta(minutes=2)


def test_rejection_at_limit_cancels_with_max_attempts_reached():
    """
    When a rejection pushes attempts to max_attempts,
    the entry exits as CANCELLED with exit_reason='MAX_ATTEMPTS_REACHED'.
    """
    original_joined = datetime(2026, 12, 15, 9, 0, 0)
    now = datetime(2026, 12, 15, 10, 0, 0)
    entry = {
        "id": 1,
        "status": "OFFERED",
        "joined_at": original_joined,
        "expires_at": now + timedelta(minutes=10),
        "viewed_at": None,
        "attempts": 2,
        "unseen_expirations": 0,
    }

    result = resolve_offer_expiration(
        entry,
        was_viewed=True,
        max_attempts=3,
        cooldown_minutes=2,
        now=now,
    )

    assert result["status"] == "CANCELLED"
    assert result["attempts"] == 3
    assert result["unseen_expirations"] == 0
    assert result["exit_reason"] == "MAX_ATTEMPTS_REACHED"


# ==========================================
# Tests for 'resolve_slot_status'
# ==========================================

_BASE_NOW = datetime(2026, 12, 15, 10, 0, 0)


@pytest.mark.parametrize(
    ("entries", "has_appointment", "schedule_cancelled", "expected"),
    [
        # --- Isolated cases ---
        pytest.param([], False, False, SlotState.FREE, id="empty_queue"),
        pytest.param(
            [
                {"id": 1, "status": "CLOSED"},
                {"id": 2, "status": "CANCELLED"},
                {"id": 3, "status": "CONFIRMED"},
            ],
            False,
            False,
            SlotState.FREE,
            id="only_inactive_entries",
        ),
        pytest.param(
            [
                {
                    "id": 1,
                    "status": "IN_QUEUE",
                    "next_offer_at": _BASE_NOW + timedelta(minutes=2),
                }
            ],
            False,
            False,
            SlotState.BLOCKED,
            id="in_queue_cooldown",
        ),
        pytest.param(
            [{"id": 1, "status": "IN_QUEUE", "next_offer_at": None}],
            False,
            False,
            SlotState.BLOCKED,
            id="in_queue_eligible",
        ),
        pytest.param(
            [
                {
                    "id": 1,
                    "status": "OFFERED",
                    "expires_at": _BASE_NOW + timedelta(minutes=10),
                }
            ],
            False,
            False,
            SlotState.OFFERED,
            id="offered_active",
        ),
        pytest.param(
            [
                {
                    "id": 1,
                    "status": "OFFERED",
                    "expires_at": _BASE_NOW - timedelta(minutes=5),
                }
            ],
            False,
            False,
            SlotState.OFFERED,
            id="offered_expired_unprocessed",
        ),
        pytest.param([], True, False, SlotState.CONFIRMED, id="appointment_only"),
        pytest.param(
            [], False, True, SlotState.CANCELLED, id="schedule_cancelled_only"
        ),
        # Overlap pairs (Precedence: CANCELLED > CONFIRMED > OFFERED > BLOCKED > FREE)
        pytest.param(
            [
                {"id": 1, "status": "IN_QUEUE", "next_offer_at": None},
                {"id": 2, "status": "OFFERED"},
            ],
            False,
            False,
            SlotState.OFFERED,
            id="overlap_offered_beats_in_queue",
        ),
        pytest.param(
            [{"id": 1, "status": "IN_QUEUE", "next_offer_at": None}],
            True,
            False,
            SlotState.CONFIRMED,
            id="overlap_appointment_beats_in_queue",
        ),
        pytest.param(
            [{"id": 1, "status": "OFFERED"}],
            True,
            False,
            SlotState.CONFIRMED,
            id="overlap_appointment_beats_offered",
        ),
        pytest.param(
            [{"id": 1, "status": "IN_QUEUE", "next_offer_at": None}],
            False,
            True,
            SlotState.CANCELLED,
            id="overlap_cancelled_beats_in_queue",
        ),
        pytest.param(
            [{"id": 1, "status": "OFFERED"}],
            False,
            True,
            SlotState.CANCELLED,
            id="overlap_cancelled_beats_offered",
        ),
        pytest.param(
            [],
            True,
            True,
            SlotState.CANCELLED,
            id="overlap_cancelled_beats_appointment",
        ),
        pytest.param(
            [
                {"id": 1, "status": "CLOSED"},
                {"id": 2, "status": "CANCELLED"},
                {"id": 3, "status": "IN_QUEUE", "next_offer_at": None},
            ],
            False,
            False,
            SlotState.BLOCKED,
            id="inactive_entries_with_in_queue",
        ),
    ],
)
def test_resolve_slot_status_combinations(
    entries, has_appointment, schedule_cancelled, expected
):
    result = resolve_slot_status(
        entries,
        has_appointment=has_appointment,
        schedule_cancelled=schedule_cancelled,
    )
    assert result == expected


# ==========================================
# Tests for 'build_new_waitlist_entry'
# ==========================================


def test_build_new_waitlist_entry_success():
    now = datetime(2026, 12, 15, 14, 0, 0)
    start_at = datetime(2026, 12, 20, 9, 0, 0)

    payload = build_new_waitlist_entry(
        org_id=1,
        professional_id=10,
        start_at=start_at,
        customer_id=55,
        slot_status=SlotState.CONFIRMED,
        customer_has_active_appointment=False,
        customer_entries_in_slot=[],
        now=now,
    )

    assert payload == {
        "org_id": 1,
        "professional_id": 10,
        "start_at": start_at,
        "customer_id": 55,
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


def test_build_new_waitlist_entry_rejects_cancelled_slot():
    now = datetime(2026, 12, 15, 14, 0, 0)
    with pytest.raises(WaitlistRuleError) as exc_info:
        build_new_waitlist_entry(
            org_id=1,
            professional_id=10,
            start_at=datetime(2026, 12, 20, 9, 0, 0),
            customer_id=55,
            slot_status=SlotState.CANCELLED,
            customer_has_active_appointment=False,
            customer_entries_in_slot=[],
            now=now,
        )
    assert exc_info.value.code == "SLOT_CANCELLED"


def test_build_new_waitlist_entry_cancelled_slot_takes_precedence_over_booked_customer():
    """Fixes precedence: CANCELLED slot (422) must win over customer_has_active_appointment (409)."""
    now = datetime(2026, 12, 15, 14, 0, 0)
    with pytest.raises(WaitlistRuleError) as exc_info:
        build_new_waitlist_entry(
            org_id=1,
            professional_id=10,
            start_at=datetime(2026, 12, 20, 9, 0, 0),
            customer_id=55,
            slot_status=SlotState.CANCELLED,
            customer_has_active_appointment=True,
            customer_entries_in_slot=[{"id": 1, "status": "IN_QUEUE"}],
            now=now,
        )
    assert exc_info.value.code == "SLOT_CANCELLED"


def test_build_new_waitlist_entry_rejects_customer_with_active_appointment():
    now = datetime(2026, 12, 15, 14, 0, 0)
    with pytest.raises(WaitlistRuleError) as exc_info:
        build_new_waitlist_entry(
            org_id=1,
            professional_id=10,
            start_at=datetime(2026, 12, 20, 9, 0, 0),
            customer_id=55,
            slot_status=SlotState.CONFIRMED,
            customer_has_active_appointment=True,
            customer_entries_in_slot=[],
            now=now,
        )
    assert exc_info.value.code == "CUSTOMER_ALREADY_BOOKED"


@pytest.mark.parametrize("active_status", ["IN_QUEUE", "OFFERED"])
def test_build_new_waitlist_entry_rejects_duplicate_active_entry(active_status):
    now = datetime(2026, 12, 15, 14, 0, 0)
    with pytest.raises(WaitlistRuleError) as exc_info:
        build_new_waitlist_entry(
            org_id=1,
            professional_id=10,
            start_at=datetime(2026, 12, 20, 9, 0, 0),
            customer_id=55,
            slot_status=SlotState.BLOCKED,
            customer_has_active_appointment=False,
            customer_entries_in_slot=[{"id": 1, "status": active_status}],
            now=now,
        )
    assert exc_info.value.code == "DUPLICATE_ACTIVE_ENTRY"


def test_build_new_waitlist_entry_rejects_free_slot():
    now = datetime(2026, 12, 15, 14, 0, 0)
    with pytest.raises(WaitlistRuleError) as exc_info:
        build_new_waitlist_entry(
            org_id=1,
            professional_id=10,
            start_at=datetime(2026, 12, 20, 9, 0, 0),
            customer_id=55,
            slot_status=SlotState.FREE,
            customer_has_active_appointment=False,
            customer_entries_in_slot=[],
            now=now,
        )
    assert exc_info.value.code == "SLOT_IS_FREE"


@pytest.mark.parametrize("inactive_status", ["CLOSED", "CANCELLED", "CONFIRMED"])
def test_build_new_waitlist_entry_allows_previous_inactive_entries(inactive_status):
    now = datetime(2026, 12, 15, 14, 0, 0)
    start_at = datetime(2026, 12, 20, 9, 0, 0)

    payload = build_new_waitlist_entry(
        org_id=1,
        professional_id=10,
        start_at=start_at,
        customer_id=55,
        slot_status=SlotState.CONFIRMED,
        customer_has_active_appointment=False,
        customer_entries_in_slot=[{"id": 1, "status": inactive_status}],
        now=now,
    )
    assert payload["status"] == "IN_QUEUE"
    assert payload["joined_at"] == now


# ==========================================
# Tests for 'build_waitlist_entry_removal'
# ==========================================


def test_build_waitlist_entry_removal_in_queue_succeeds():
    entry = {
        "id": 10,
        "status": "IN_QUEUE",
        "joined_at": datetime(2026, 12, 15, 9, 0, 0),
        "attempts": 1,
        "unseen_expirations": 0,
    }

    update_payload = build_waitlist_entry_removal(entry)

    assert update_payload == {
        "status": "CANCELLED",
        "exit_reason": "REMOVED_BY_ORGANIZATION",
        "expires_at": None,
        "next_offer_at": None,
    }


def test_build_waitlist_entry_removal_offered_raises_422_error():
    entry = {
        "id": 10,
        "status": "OFFERED",
    }

    with pytest.raises(WaitlistRuleError) as exc_info:
        build_waitlist_entry_removal(entry)

    assert exc_info.value.code == "ENTRY_CURRENTLY_OFFERED"


@pytest.mark.parametrize("terminal_status", ["CLOSED", "CANCELLED", "CONFIRMED"])
def test_build_waitlist_entry_removal_terminal_status_raises_409_error(terminal_status):
    entry = {
        "id": 10,
        "status": terminal_status,
    }

    with pytest.raises(WaitlistRuleError) as exc_info:
        build_waitlist_entry_removal(entry)

    assert exc_info.value.code == "ENTRY_NOT_IN_QUEUE"


def test_build_waitlist_entry_removal_does_not_mutate_queue_position_fields():
    """
    Explicitly verifies that joined_at, attempts, and unseen_expirations are absent
    from the removal payload so queue order and counters remain untouched.
    """
    update_payload = build_waitlist_entry_removal({"id": 10, "status": "IN_QUEUE"})

    assert "joined_at" not in update_payload
    assert "attempts" not in update_payload
    assert "unseen_expirations" not in update_payload


# ==========================================
# Tests for 'build_waitlist_offer'
# ==========================================


def test_build_waitlist_offer_sets_offered_status_and_expiration():
    now = datetime(2026, 12, 16, 10, 0, 0)
    entry = {
        "id": 42,
        "status": "IN_QUEUE",
        "viewed_at": datetime(2026, 12, 15, 8, 0, 0),
    }

    offer_payload = build_waitlist_offer(entry, offer_minutes=13, now=now)

    assert offer_payload == {
        "status": "OFFERED",
        "expires_at": now + timedelta(minutes=13),
        "viewed_at": None,
    }


@pytest.mark.parametrize(
    "invalid_status", ["OFFERED", "CONFIRMED", "CLOSED", "CANCELLED"]
)
def test_build_waitlist_offer_rejects_non_in_queue_entry(invalid_status):
    now = datetime(2026, 12, 16, 10, 0, 0)
    with pytest.raises(WaitlistRuleError) as exc_info:
        build_waitlist_offer(
            {"id": 42, "status": invalid_status}, offer_minutes=13, now=now
        )

    assert exc_info.value.code == "ENTRY_NOT_IN_QUEUE"


# ==========================================
# Tests for 'validate_offer_confirmation'
# ==========================================


def test_validate_offer_confirmation_success():
    now = datetime(2026, 12, 16, 10, 0, 0)
    entry = {"id": 1, "status": "OFFERED", "expires_at": now + timedelta(minutes=10)}

    res = validate_offer_confirmation(
        entry,
        schedule_cancelled=False,
        slot_has_active_appointment=False,
        now=now,
    )
    assert res == {
        "status": "CONFIRMED",
        "exit_reason": "CONFIRMED",
        "expires_at": None,
        "next_offer_at": None,
    }


@pytest.mark.parametrize(
    ("status", "exit_reason"),
    [
        ("IN_QUEUE", None),
        ("CLOSED", "SLOT_BOOKED"),
        ("CANCELLED", "MAX_ATTEMPTS_REACHED"),
        ("CANCELLED", "REMOVED_BY_ORGANIZATION"),
    ],
)
def test_validate_offer_confirmation_non_offered_raises_422(status, exit_reason):
    now = datetime(2026, 12, 16, 10, 0, 0)
    with pytest.raises(WaitlistRuleError) as exc_info:
        validate_offer_confirmation(
            {
                "id": 1,
                "status": status,
                "exit_reason": exit_reason,
                "expires_at": now + timedelta(minutes=10),
            },
            schedule_cancelled=False,
            slot_has_active_appointment=False,
            now=now,
        )
    assert exc_info.value.code == "CONFIRM_ENTRY_NOT_OFFERED"


def test_validate_offer_confirmation_cancelled_by_schedule_raises_slot_cancelled():
    now = datetime(2026, 12, 16, 10, 0, 0)
    with pytest.raises(WaitlistRuleError) as exc_info:
        validate_offer_confirmation(
            {
                "id": 1,
                "status": "CANCELLED",
                "exit_reason": "SCHEDULE_CANCELLED",
                "expires_at": None,
            },
            schedule_cancelled=False,
            slot_has_active_appointment=False,
            now=now,
        )
    assert exc_info.value.code == "SLOT_CANCELLED"
    assert str(exc_info.value) == "Appointment cancelled."


def test_validate_offer_confirmation_expired_raises_422():
    now = datetime(2026, 12, 16, 10, 0, 0)
    with pytest.raises(WaitlistRuleError) as exc_info:
        validate_offer_confirmation(
            {"id": 1, "status": "OFFERED", "expires_at": now},
            schedule_cancelled=False,
            slot_has_active_appointment=False,
            now=now,
        )
    assert exc_info.value.code == "CONFIRM_OFFER_EXPIRED"


def test_validate_offer_confirmation_cancelled_schedule_raises_422():
    now = datetime(2026, 12, 16, 10, 0, 0)
    with pytest.raises(WaitlistRuleError) as exc_info:
        validate_offer_confirmation(
            {"id": 1, "status": "OFFERED", "expires_at": now + timedelta(minutes=10)},
            schedule_cancelled=True,
            slot_has_active_appointment=False,
            now=now,
        )
    assert exc_info.value.code == "SLOT_CANCELLED"


def test_validate_offer_confirmation_slot_already_booked_raises_409():
    now = datetime(2026, 12, 16, 10, 0, 0)
    with pytest.raises(WaitlistRuleError) as exc_info:
        validate_offer_confirmation(
            {"id": 1, "status": "OFFERED", "expires_at": now + timedelta(minutes=10)},
            schedule_cancelled=False,
            slot_has_active_appointment=True,
            now=now,
        )
    assert exc_info.value.code == "SLOT_ALREADY_BOOKED"


@pytest.mark.parametrize(
    ("status", "is_expired", "schedule_cancelled", "has_appointment", "expected_code"),
    [
        # non-OFFERED wins over expired, cancelled schedule, and active appointment
        ("IN_QUEUE", True, True, True, "CONFIRM_ENTRY_NOT_OFFERED"),
        # expired OFFERED wins over cancelled schedule and active appointment
        ("OFFERED", True, True, True, "CONFIRM_OFFER_EXPIRED"),
        # valid OFFERED + cancelled schedule wins over active appointment (422 beats 409)
        ("OFFERED", False, True, True, "SLOT_CANCELLED"),
    ],
)
def test_validate_offer_confirmation_precedence_overlaps(
    status, is_expired, schedule_cancelled, has_appointment, expected_code
):
    now = datetime(2026, 12, 16, 10, 0, 0)
    expires_at = (
        now - timedelta(minutes=1) if is_expired else now + timedelta(minutes=10)
    )

    with pytest.raises(WaitlistRuleError) as exc_info:
        validate_offer_confirmation(
            {"id": 1, "status": status, "expires_at": expires_at},
            schedule_cancelled=schedule_cancelled,
            slot_has_active_appointment=has_appointment,
            now=now,
        )
    assert exc_info.value.code == expected_code


# ==========================================
# Tests for Panel & Notice Pure Rules
# ==========================================


def test_compute_offer_seconds_remaining():
    now = datetime(2026, 12, 16, 10, 0, 0)
    assert compute_offer_seconds_remaining(now + timedelta(seconds=95), now) == 95
    assert compute_offer_seconds_remaining(now, now) == 0
    assert compute_offer_seconds_remaining(now - timedelta(seconds=10), now) == 0


def test_compute_queue_positions_includes_cooldown_and_ignores_non_in_queue():
    now = datetime(2026, 12, 16, 10, 0, 0)
    entries = [
        {
            "id": 10,
            "status": "CLOSED",
            "joined_at": now - timedelta(hours=3),
            "next_offer_at": None,
        },
        {
            "id": 20,
            "status": "IN_QUEUE",
            "joined_at": now - timedelta(hours=2),
            "next_offer_at": now + timedelta(minutes=2),
        },
        {
            "id": 30,
            "status": "IN_QUEUE",
            "joined_at": now - timedelta(hours=1),
            "next_offer_at": None,
        },
    ]

    positioned = compute_queue_positions(entries, now)
    assert [e["id"] for e in positioned] == [20, 30]
    assert positioned[0]["position"] == 1
    assert positioned[0]["in_cooldown"] is True
    assert positioned[1]["position"] == 2
    assert positioned[1]["in_cooldown"] is False


@pytest.mark.parametrize(
    ("status", "exit_reason"),
    [
        ("CLOSED", "SLOT_BOOKED"),
        ("CANCELLED", "SCHEDULE_CANCELLED"),
        ("CANCELLED", "MAX_ATTEMPTS_REACHED"),
        ("CANCELLED", "MAX_UNVIEWED_REACHED"),
    ],
)
def test_validate_waitlist_notice_mark_valid(status, exit_reason):
    validate_waitlist_notice_mark({"status": status, "exit_reason": exit_reason})


@pytest.mark.parametrize(
    ("status", "exit_reason"),
    [
        ("IN_QUEUE", None),
        ("OFFERED", None),
        ("CONFIRMED", "CONFIRMED"),
        ("CANCELLED", "REMOVED_BY_ORGANIZATION"),
    ],
)
def test_validate_waitlist_notice_mark_invalid_raises_409(status, exit_reason):
    with pytest.raises(WaitlistRuleError) as exc_info:
        validate_waitlist_notice_mark({"status": status, "exit_reason": exit_reason})
    assert exc_info.value.code == "ENTRY_NOT_NOTIFIABLE"
