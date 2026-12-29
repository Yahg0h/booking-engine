"""
Transactional Outbox service:
- Atomic insertion inside business transactions (Step 10.1).
- Atomic conditional claim & retry state machine (Steps 10.3, 10.4, 10.5).
- Idempotent handler using `waitlist_entries.notified_at` (Step 10.6).
- Safe post-commit dispatch helper (Step 10.7).
- Sweeper recovery for stale PENDING (>25s) and stuck PROCESSING (>120s) rows (Steps 11.1, 11.2).
"""

import json
import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.database import engine

logger = logging.getLogger(__name__)

EVENT_APPOINTMENT_SLOT_RELEASED = "APPOINTMENT_SLOT_RELEASED"
OUTBOX_MAX_RETRIES = 5
OUTBOX_BACKOFF_SECONDS: tuple[int, ...] = (10, 30, 90, 270)


def compute_retry_countdown(retry_count: int) -> int:
    """Returns exponential backoff countdown in seconds (10s, 30s, 90s, 270s)."""
    index = max(0, min(retry_count - 1, len(OUTBOX_BACKOFF_SECONDS) - 1))
    return OUTBOX_BACKOFF_SECONDS[index]


async def insert_outbox_event(
    conn: AsyncConnection,
    *,
    event_type: str,
    aggregate_id: int,
    payload: dict[str, Any],
) -> int:
    """
    Step 10.1: Inserts an outbox event row within an active transaction.
    Automatically rolls back if the enclosing transaction fails.
    """
    await conn.execute(
        text(
            """
            INSERT INTO outbox_events (event_type, aggregate_id, payload, status, retry_count)
            VALUES (:event_type, :aggregate_id, CAST(:payload AS JSON), 'PENDING', 0)
            """
        ),
        {
            "event_type": event_type,
            "aggregate_id": int(aggregate_id),
            "payload": json.dumps(payload, default=str),
        },
    )
    res = await conn.execute(text("SELECT LAST_INSERT_ID()"))
    return int(res.scalar())


def dispatch_outbox_event(event_id: int) -> None:
    """
    Step 10.7: Enqueues `process_outbox_event` after COMMIT.
    Swallows broker dispatch errors safely because the periodic sweeper recovers
    any PENDING event older than 25 seconds.
    """
    from app.worker.tasks.outbox_tasks import process_outbox_event

    try:
        process_outbox_event.delay(int(event_id))
    except Exception as exc:
        logger.warning(
            "Failed to enqueue outbox_event_id=%s after COMMIT; sweeper will recover: %s",
            event_id,
            exc,
        )


async def _execute_outbox_handler(
    conn: AsyncConnection,
    event_row: dict[str, Any],
    now: datetime,
) -> None:
    """
    Step 10.6: Idempotent external side-effect handler.
    Re-reads DB state before acting and uses `notified_at` so duplicate executions
    never emit duplicate customer notifications.
    """
    raw_payload = event_row["payload"]
    payload = json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload

    if event_row["event_type"] == EVENT_APPOINTMENT_SLOT_RELEASED:
        offered_entry_id = payload.get("offered_waitlist_entry_id")
        if offered_entry_id is None:
            return

        # Re-read waitlist entry state from DB
        entry_res = await conn.execute(
            text(
                """
                SELECT id, org_id, status, notified_at
                FROM waitlist_entries
                WHERE id = :id
                FOR UPDATE
                """
            ),
            {"id": int(offered_entry_id)},
        )
        entry = entry_res.mappings().one_or_none()
        if entry is None:
            return

        # Idempotency guard: if already notified or no longer OFFERED, do nothing
        if entry["notified_at"] is not None or entry["status"] != "OFFERED":
            return

        # Mark customer notice as sent idempotently
        await conn.execute(
            text(
                """
                UPDATE waitlist_entries
                SET notified_at = COALESCE(notified_at, :now)
                WHERE id = :id AND notified_at IS NULL
                """
            ),
            {"id": int(offered_entry_id), "now": now},
        )
        logger.info(
            "Outbox external notice dispatched idempotently: event_id=%s, waitlist_entry_id=%s",
            event_row["id"],
            offered_entry_id,
        )


async def process_single_outbox_event(
    event_id: int,
    *,
    db_engine: AsyncEngine | None = None,
    handler_override=None,
) -> dict[str, Any]:
    """
    Steps 10.3, 10.4, 10.5, 10.6:
    1. Atomically claims the event (`PENDING` or stale `PROCESSING > 120s`) and increments `retry_count`.
    2. Executes the idempotent handler.
    3. On success -> marks `PROCESSED` with `processed_at`.
    4. On failure -> if `retry_count < 5`, returns to `PENDING` with backoff countdown;
       if `retry_count >= 5`, marks `FAILED` and logs structured error.
    """
    target_engine = db_engine or engine
    now_naive = datetime.now(UTC).replace(tzinfo=None)

    # Step 10.3: Atomic claim
    async with target_engine.begin() as conn:
        claim_res = await conn.execute(
            text(
                """
                UPDATE outbox_events
                SET status = 'PROCESSING',
                    retry_count = retry_count + 1
                WHERE id = :id
                  AND (
                      status = 'PENDING'
                      OR (status = 'PROCESSING' AND updated_at < NOW() - INTERVAL 120 SECOND)
                  )
                """
            ),
            {"id": int(event_id)},
        )
        if claim_res.rowcount == 0:
            return {"status": "SKIPPED", "event_id": int(event_id)}

        row_res = await conn.execute(
            text("SELECT * FROM outbox_events WHERE id = :id"),
            {"id": int(event_id)},
        )
        event_row = dict(row_res.mappings().one())

    current_retry = int(event_row["retry_count"])
    handler = handler_override or _execute_outbox_handler

    try:
        async with target_engine.begin() as conn:
            await handler(conn, event_row, now_naive)

            # Step 10.5: Mark PROCESSED
            await conn.execute(
                text(
                    """
                    UPDATE outbox_events
                    SET status = 'PROCESSED',
                        processed_at = :now
                    WHERE id = :id AND status = 'PROCESSING'
                    """
                ),
                {"id": int(event_id), "now": now_naive},
            )

        return {
            "status": "PROCESSED",
            "event_id": int(event_id),
            "retry_count": current_retry,
        }
    except Exception as exc:
        # Step 10.4: Failure handling with DB retry_count as single source of truth
        if current_retry < OUTBOX_MAX_RETRIES:
            countdown = compute_retry_countdown(current_retry)
            async with target_engine.begin() as conn:
                await conn.execute(
                    text(
                        """
                        UPDATE outbox_events
                        SET status = 'PENDING',
                            next_attempt_at = NOW() + INTERVAL :countdown SECOND
                        WHERE id = :id AND status = 'PROCESSING'
                        """
                    ),
                    {"id": int(event_id), "countdown": int(countdown)},
                )
            logger.warning(
                "Outbox event failed (will retry): event_id=%s, retry_count=%s/%s, countdown=%ss, error=%s",
                event_id,
                current_retry,
                OUTBOX_MAX_RETRIES,
                countdown,
                exc,
            )
            return {
                "status": "RETRY_SCHEDULED",
                "event_id": int(event_id),
                "retry_count": current_retry,
                "countdown": countdown,
            }

        async with target_engine.begin() as conn:
            await conn.execute(
                text(
                    """
                    UPDATE outbox_events
                    SET status = 'FAILED'
                    WHERE id = :id AND status = 'PROCESSING'
                    """
                ),
                {"id": int(event_id)},
            )
        logger.error(
            "Outbox event permanently FAILED after max retries: event_id=%s, event_type=%s, aggregate_id=%s, retry_count=%s, error=%s",
            event_id,
            event_row["event_type"],
            event_row["aggregate_id"],
            current_retry,
            exc,
        )
        return {
            "status": "FAILED",
            "event_id": int(event_id),
            "retry_count": current_retry,
        }


async def sweep_outbox_events(
    *,
    db_engine: AsyncEngine | None = None,
) -> dict[str, int]:
    """
    Steps 11.1 & 11.2:
    - Step 11.2: Rescues stuck `PROCESSING` rows older than 120s back to `PENDING`
      WITHOUT incrementing `retry_count`.
    - Step 11.1: Finds `PENDING` rows with `next_attempt_at <= NOW() - INTERVAL 25 SECOND`,
      pushes `next_attempt_at` forward by 60s to prevent duplicate broker enqueues on the
      next 30s tick, and dispatches them to Celery.
    """
    target_engine = db_engine or engine

    async with target_engine.begin() as conn:
        # Step 11.2: Recover crashed PROCESSING events without incrementing retry_count
        rescue_res = await conn.execute(
            text(
                """
                UPDATE outbox_events
                SET status = 'PENDING'
                WHERE status = 'PROCESSING'
                  AND updated_at < NOW() - INTERVAL 120 SECOND
                """
            )
        )
        rescued_count = int(rescue_res.rowcount or 0)

        # Step 11.1: Fetch PENDING events eligible for attempt (uses idx_outbox_status_next_attempt)
        pending_res = await conn.execute(
            text(
                """
                SELECT id FROM outbox_events
                WHERE status = 'PENDING'
                  AND next_attempt_at <= NOW() - INTERVAL 25 SECOND
                ORDER BY next_attempt_at ASC, id ASC
                LIMIT 100
                """
            )
        )
        pending_ids = [int(row[0]) for row in pending_res.all()]

        if pending_ids:
            placeholders = ", ".join(f":id_{i}" for i in range(len(pending_ids)))
            params = {f"id_{i}": eid for i, eid in enumerate(pending_ids)}
            await conn.execute(
                text(
                    f"""
                    UPDATE outbox_events
                    SET next_attempt_at = NOW() + INTERVAL 60 SECOND
                    WHERE id IN ({placeholders})
                      AND status = 'PENDING'
                    """
                ),
                params,
            )

    for event_id in pending_ids:
        dispatch_outbox_event(event_id)

    return {
        "rescued_processing": rescued_count,
        "dispatched_pending": len(pending_ids),
    }
