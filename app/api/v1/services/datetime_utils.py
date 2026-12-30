"""
UTC normalization and second-precision datetime utilities used at API boundaries
and lock key generation.
"""

from datetime import datetime, timezone


def normalize_start_at(value: datetime) -> datetime:
    """
    Converts an aware datetime to UTC, strips tzinfo, and truncates microseconds.

    Args:
        dt: The datetime object to normalize

    Returns:
        datetime: Naive UTC datetime with `microsecond=0`
    """
    if value.tzinfo is None:
        utc_dt = value
    else:
        utc_dt = value.astimezone(timezone.utc).replace(tzinfo=None)

    return utc_dt.replace(microsecond=0)
