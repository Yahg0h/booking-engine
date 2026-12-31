from datetime import datetime, timedelta, timezone

from app.api.v1.services.datetime_utils import normalize_start_at


def test_normalize_start_at_naive_treated_as_utc():
    dt_naive = datetime(2026, 12, 28, 15, 30, 0)
    result = normalize_start_at(dt_naive)

    assert result == datetime(2026, 12, 28, 15, 30, 0)
    assert result.tzinfo is None


def test_normalize_start_at_aware_other_timezone_converts_to_naive_utc():
    tz_sp = timezone(timedelta(hours=-3))
    dt_sp = datetime(2026, 12, 28, 12, 30, 0, tzinfo=tz_sp)
    result = normalize_start_at(dt_sp)

    assert result == datetime(2026, 12, 28, 15, 30, 0)
    assert result.tzinfo is None


def test_normalize_start_at_truncates_microseconds():
    tz_sp = timezone(timedelta(hours=-3))
    dt_with_micros = datetime(2026, 12, 28, 12, 30, 45, 987654, tzinfo=tz_sp)
    result = normalize_start_at(dt_with_micros)

    assert result == datetime(2026, 12, 28, 15, 30, 45)
    assert result.microsecond == 0
    assert result.tzinfo is None


def test_normalize_start_at_is_idempotent():
    dt_aware = datetime(
        2026, 12, 28, 12, 30, 45, 123456, tzinfo=timezone(timedelta(hours=-3))
    )
    once = normalize_start_at(dt_aware)
    twice = normalize_start_at(once)

    assert once == twice
    assert twice.tzinfo is None
