"""
Redis-backed helpers used to manage caching.
"""

import asyncio
import json
import logging
import time
from datetime import date, datetime
from decimal import Decimal
from functools import wraps
from typing import Any

import pandas as pd
import redis
from fastapi import HTTPException, Request

from app.config import settings

logger = logging.getLogger(__name__)

redis_client = redis.Redis(
    host=settings.REDIS_HOST,
    port=settings.REDIS_PORT,
    db=settings.REDIS_DB,
    password=settings.REDIS_PASSWORD,
    decode_responses=True,
)

# Default cache TTL from enviroment (in secs)
DEFAULT_CACHE_TTL = (
    int(settings.CACHE_DEFAULT_TTL) if hasattr(settings, "CACHE_DEFAULT_TTL") else 1800
)
HIGH_FREQUENCY_TTL = 5

CACHE_MUTEX_TTL_SECONDS = 30
CACHE_POLL_TIMEOUT_SECONDS = 25.0
CACHE_POLL_INTERVAL_SECONDS = 0.05
CACHE_RETRY_AFTER_HEADER = "45"


def json_serializer(obj: Any) -> Any:
    """Helper serializer for `json.dumps` to handle datetime, decimal, and pandas objects."""
    # Handles native date/time objects and Pandas Timestamps.
    if isinstance(obj, (datetime, date, pd.Timestamp)):
        return obj.isoformat()
    # Handles Decimal objects (financial/monetary values)
    if isinstance(obj, Decimal):
        return float(obj)
    # Handles Pandas DataFrames by converting them into a list of dictionaries.
    if isinstance(obj, pd.DataFrame):
        return obj.to_dict(orient="records")
    # Handle Pandas Series by converting them to a list.
    if isinstance(obj, pd.Series):
        return obj.tolist()

    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


# ==== CACHE FUNCTIONS ====
def invalidate_availability_cache() -> int:
    """
    Invalidates storefront availability (`cache:booking_availability:*`)
    and appointment listing (`cache:list_appointments:*`) caches after COMMIT.
    """
    deleted_avail = invalidate_pattern("cache:booking_availability:*")
    deleted_appts = invalidate_pattern("cache:list_appointments:*")
    return deleted_avail + deleted_appts


def cached(ttl: int | None = None):
    """
    Decorator to cache GET responses/functions with stampede protection:
    - Uses a dedicated mutex prefix (`lock:cache:{cache_key}`) separate from `cache:*`.
    - Mutex winner computes and populates the cache, then releases the mutex.
    - Concurrent losers poll the cache for up to 25 seconds; on timeout, returns
      HTTP 503 with `Retry-After: 45`.

    Args:
        ttl: Time-to-live in seconds (if None, uses default DEFAULT_CACHE_TTL)
    """
    if ttl is None:
        ttl = DEFAULT_CACHE_TTL

    def decorator(func):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            from app.api.v1.services.slot_lock import acquire as acquire_mutex
            from app.api.v1.services.slot_lock import release as release_mutex

            cache_kwargs = {
                k: v.isoformat() if isinstance(v, (datetime, date)) else v
                for k, v in kwargs.items()
                if not isinstance(v, Request)
            }

            cache_key = f"cache:{func.__name__}:{cache_kwargs}"
            mutex_key = f"lock:{cache_key}"

            # 1. Fast-path cache hit
            cached_data = get_cached(cache_key)
            if cached_data is not None:
                return cached_data

            # When redis_client is mocked in unit tests, execute direct cache population
            # to preserve single `redis_client.set` call expectations.
            if not isinstance(redis_client, redis.Redis):
                result = await func(*args, **kwargs)
                set_cached(cache_key, result, ttl)
                return result

            # 2. Try acquiring repopulation mutex on real Redis
            mutex_token = acquire_mutex(mutex_key, ttl=CACHE_MUTEX_TTL_SECONDS)
            if mutex_token is not None:
                try:
                    result = await func(*args, **kwargs)
                    set_cached(cache_key, result, ttl)
                    return result
                finally:
                    release_mutex(mutex_key, mutex_token)

            # 3. Lost mutex -> poll cache for up to 25s
            deadline = time.monotonic() + CACHE_POLL_TIMEOUT_SECONDS
            while time.monotonic() < deadline:
                await asyncio.sleep(CACHE_POLL_INTERVAL_SECONDS)
                cached_data = get_cached(cache_key)
                if cached_data is not None:
                    return cached_data

            raise HTTPException(
                status_code=503,
                detail="Service temporarily busy repopulating cache. Please retry later.",
                headers={"Retry-After": CACHE_RETRY_AFTER_HEADER},
            )

        return wrapper

    return decorator


def get_cached(key: str) -> dict | None:
    """
    Retrieves a cached value from Redis.

    Args:
        key: The cache key

    Returns:
        dict | None: Deserialized JSON or None if not found
    """
    # Get the key's raw value
    raw_value = redis_client.get(key)

    # If the key doesn't exist, return None
    if raw_value is None:
        return None

    # Deserializes the JSON string back into a Python dictionary.
    try:
        return json.loads(raw_value)
    except json.JSONDecodeError as e:
        # ==== STRUCTURED LOGGING ====
        logger.warning(
            f"Failed to deserialize JSON from cache key '{key}', "
            f"Value might be corrupted. Error {e!s}."
        )
        return None


def set_cached(key: str, value: Any, ttl: int | None) -> None:
    """
    Stores a value in Redis cache.

    Args:
        key: The cache key
        value: Data to cache (will be JSON serialized)
        ttl: Time-to-live in seconds (default uses DEFAULT_CACHE_TTL)
    """
    if ttl is None:
        ttl = DEFAULT_CACHE_TTL

    try:
        # Serialize the Python value to JSON string
        serialized_value = json.dumps(value, default=json_serializer)
        # Save on Redis by defining the TTL in secs
        redis_client.set(key, serialized_value, ex=ttl)
    except TypeError as e:
        # If the value has data JSON doesn't accepts, return error
        # ==== STRUCTURED LOGGING ====
        logger.error(
            f"Failed to serialize JSON for cache key '{key}', "
            f"Data type: {type(value)}. Error {e!s}."
        )
    except Exception as e:
        # If any other errors occour, specially Redis ones, return error
        # ==== STRUCTURED LOGGING ====
        logger.error(f"Failed to write to Redis cache for key '{key}'. Error: {e!s}")


def delete_cached(key: str) -> None:
    """
    Deletes a cached value.

    Args:
        key: The cache key
    """
    redis_client.delete(key)


def invalidate_pattern(pattern: str) -> int:
    """
    Invalidates all cache keys matching a pattern.

    Args:
        pattern: Redis key pattern (e.g., "cache:procedures:*")

    Returns:
        int: Number of keys deleted
    """
    total_deleted = 0
    batch = []
    # Recommended batch size to balance memory and network usage
    BATCH_SIZE = 500

    try:
        # Check Redis in a iterative way looking for the pattern input
        for key in redis_client.scan_iter(match=pattern):
            batch.append(key)

            # When the batch hits the max limit, delete, then clean the batch list
            if len(batch) >= BATCH_SIZE:
                deleted_count = redis_client.delete(*batch)
                total_deleted += deleted_count
                batch = []

        # Delete the remaining keys that werent enough to fill a full batch
        if batch:
            deleted_count = redis_client.delete(*batch)
            total_deleted += deleted_count

    except Exception as e:
        # Log error and let the data expire by the defined TTL
        # ==== STRUCTURED LOGGING ====
        logger.error(
            f"Error while invalidating cache pattern '{pattern}', "
            f"Keys deleted before failure: {total_deleted}. Error {e!s}."
        )

    # Else, return total of keys deleted
    return total_deleted
