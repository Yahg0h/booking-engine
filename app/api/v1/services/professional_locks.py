"""
Deterministic row-level locking helpers for professionals.
Acquires InnoDB `FOR UPDATE` locks in ascending ID order to prevent deadlocks
across concurrent cross-professional operations.
"""

from collections.abc import Sequence

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncConnection


async def lock_professionals(
    conn: AsyncConnection,
    professional_ids: Sequence[int],
) -> list[int]:
    """
    Deduplicates and sorts `professional_ids` in ascending order, then acquires
    InnoDB `FOR UPDATE` row locks in deterministic order.

    Args:
        conn: Active SQLAlchemy async database connection
        professional_ids: Sequence of professional IDs to lock

    Returns:
        list[int]: Deduplicated professional IDs in the exact ascending order locked
    """
    ordered_ids = sorted({int(pid) for pid in professional_ids})
    if not ordered_ids:
        return []

    if len(ordered_ids) == 1:
        await conn.execute(
            text("SELECT id FROM professionals WHERE id = :professional_id FOR UPDATE"),
            {"professional_id": ordered_ids[0]},
        )
        return ordered_ids

    stmt = text(
        """
        SELECT id FROM professionals
        WHERE id IN :professional_ids
        ORDER BY id ASC
        FOR UPDATE
        """
    ).bindparams(bindparam("professional_ids", expanding=True))

    await conn.execute(stmt, {"professional_ids": ordered_ids})
    return ordered_ids
