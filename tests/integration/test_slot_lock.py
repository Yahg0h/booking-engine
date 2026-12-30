import time
from datetime import datetime, timedelta, timezone

from app.api.v1.services.cache_service import redis_client
from app.api.v1.services.slot_lock import acquire, release, slot_lock_key


def test_slot_lock_key_same_instant_across_timezones():
    dt_utc = datetime(2026, 12, 28, 15, 0, 0, tzinfo=timezone.utc)
    dt_naive = datetime(2026, 12, 28, 15, 0, 0)
    dt_sp = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone(timedelta(hours=-3)))
    dt_tokyo = datetime(2026, 12, 29, 0, 0, 0, tzinfo=timezone(timedelta(hours=9)))

    k_utc = slot_lock_key(7, dt_utc)
    k_naive = slot_lock_key(7, dt_naive)
    k_sp = slot_lock_key(7, dt_sp)
    k_tokyo = slot_lock_key(7, dt_tokyo)

    assert k_utc == k_naive == k_sp == k_tokyo
    assert k_utc == f"lock:slot:7:{int(dt_utc.timestamp())}"


def test_acquire_returns_token_and_second_acquire_returns_none():
    key = "lock:slot:999:1798470000"
    redis_client.delete(key)

    try:
        token_1 = acquire(key, ttl=8)
        assert token_1 is not None
        assert isinstance(token_1, str)

        token_2 = acquire(key, ttl=8)
        assert token_2 is None
    finally:
        if token_1:
            release(key, token_1)


def test_release_after_expiration_does_not_delete_new_owner_lock():
    key = "lock:slot:999:1798470060"
    redis_client.delete(key)

    token_a = acquire(key, ttl=1)
    assert token_a is not None

    # Awaits the expiration of lock A
    time.sleep(1.1)

    # Process B takes the lock
    token_b = acquire(key, ttl=8)
    assert token_b is not None
    assert token_b != token_a

    try:
        # Process A attempts a late release -> should return False
        assert release(key, token_a) is False
        # B's lock remains intact in Redis
        assert redis_client.get(key) == token_b
    finally:
        assert release(key, token_b) is True
        assert redis_client.get(key) is None
