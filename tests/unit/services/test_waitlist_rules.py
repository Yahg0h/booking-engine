from datetime import datetime, timedelta

from app.api.v1.services.waitlist_rules import select_next_eligible_entry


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
