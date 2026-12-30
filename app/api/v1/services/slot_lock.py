"""
Token-owned Redis distributed locks per appointment time slot.
Uses atomic SET NX EX acquisition and Lua ownership verification on release.
"""

from datetime import datetime, timezone
from uuid import uuid4

import redis

from app.api.v1.services.cache_service import redis_client

DEFAULT_SLOT_LOCK_TTL = 8

_RELEASE_LOCK_LUA = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("DEL", KEYS[1])
else
    return 0
end
"""

_release_script = redis_client.register_script(_RELEASE_LOCK_LUA)


def slot_lock_key(professional_id: int, start_at: datetime) -> str:
    """
    Builds the canonical Redis lock key for a professional's time slot.

    Args:
        professional_id: The ID of the professional
        start_at: The appointment start datetime (normalized to UTC)

    Returns:
        str: Formatted lock key `lock:slot:{professional_id}:{utc_epoch_seconds}`
    """
    if start_at.tzinfo is None:
        normalized_utc = start_at.replace(tzinfo=timezone.utc)
    else:
        normalized_utc = start_at.astimezone(timezone.utc)

    epoch_seconds = int(normalized_utc.timestamp())
    return f"lock:slot:{professional_id}:{epoch_seconds}"


def acquire(
    key: str,
    ttl: int = DEFAULT_SLOT_LOCK_TTL,
    client: redis.Redis | None = None,
) -> str | None:
    """
    Attempts to acquire an exclusive Redis lock with a unique UUID owner token.

    Args:
        key: The Redis key to lock
        ttl: Lock expiration time in seconds (default: 8)
        client: Optional Redis client override (defaults to `redis_client`)

    Returns:
        str | None: The generated UUID owner token if acquired, or None if already held
    """
    target_client = client or redis_client
    token = str(uuid4())
    acquired = target_client.set(key, token, nx=True, ex=ttl)
    return token if acquired else None


def release(
    key: str,
    token: str,
    client: redis.Redis | None = None,
) -> bool:
    """
    Atomically releases a Redis lock only if the stored value matches `token`.

    Args:
        key: The Redis lock key to release
        token: The UUID owner token returned by `acquire`
        client: Optional Redis client override (defaults to `redis_client`)

    Returns:
        bool: True if the key was deleted by this owner, False if expired or owned by another caller
    """
    if client is not None:
        script = client.register_script(_RELEASE_LOCK_LUA)
        deleted = script(keys=[key], args=[token])
    else:
        deleted = _release_script(keys=[key], args=[token])
    return bool(deleted)
