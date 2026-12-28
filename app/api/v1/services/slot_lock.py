"""
Token-owned distributed Redis locks for appointment slots.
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
    Generates the standardized lock key: lock:slot:{professional_id}:{epoch}.

    - Naive datetimes (tzinfo is None) are explicitly treated as UTC.
    - Timezone-aware datetimes are converted to UTC before computing the Unix epoch.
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
    Atomically acquires a lock with SET NX EX using a unique UUID token.

    Returns the owner token string if acquired, or None if the lock is already held.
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
    Atomically releases the lock via Lua script only if its stored value matches `token`.

    Returns True if the key was deleted, False if it was already expired or owned by another caller.
    """
    if client is not None:
        script = client.register_script(_RELEASE_LOCK_LUA)
        deleted = script(keys=[key], args=[token])
    else:
        deleted = _release_script(keys=[key], args=[token])
    return bool(deleted)
