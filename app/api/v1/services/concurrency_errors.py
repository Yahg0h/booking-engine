"""
Domain exceptions and database error translation helpers for concurrency conflicts.
"""

from collections.abc import Generator
from contextlib import contextmanager

from sqlalchemy.exc import IntegrityError, OperationalError

MYSQL_ERR_DUP_ENTRY = 1062
MYSQL_ERR_LOCK_WAIT_TIMEOUT = 1205
MYSQL_ERR_DEADLOCK = 1213


class SlotConflictError(ValueError):
    """
    Raised when a time slot or professional lock cannot be acquired due to
    concurrent modification, duplicate active booking (1062), or lock timeout (1205).
    Inherits from ValueError for compatibility with domain validation handlers.
    """


class InvalidAppointmentTransitionError(ValueError):
    """
    Raised when an appointment update/reschedule payload violates domain constraints
    and should be rejected with HTTP 422 Unprocessable Entity.
    """


def _extract_mysql_error_code(exc: BaseException) -> int | None:
    orig = getattr(exc, "orig", None)
    args = getattr(orig, "args", ())
    if args and isinstance(args[0], int):
        return args[0]
    return None


@contextmanager
def translate_db_conflict(
    message: str = "This time slot is currently unavailable due to a concurrent update. Please try again.",
) -> Generator[None]:
    """
    Context manager that translates MySQL 1062 (Duplicate entry),
    1205 (Lock wait timeout exceeded), and 1213 (Deadlock found) into `SlotConflictError`.
    """
    try:
        yield
    except IntegrityError as exc:
        if _extract_mysql_error_code(exc) == MYSQL_ERR_DUP_ENTRY:
            raise SlotConflictError(message) from exc
        raise
    except OperationalError as exc:
        if _extract_mysql_error_code(exc) in (
            MYSQL_ERR_LOCK_WAIT_TIMEOUT,
            MYSQL_ERR_DEADLOCK,
        ):
            raise SlotConflictError(message) from exc
        raise
