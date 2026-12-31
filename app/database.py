"""
Database async connection configuration for Booking Engine + Database status check.
"""

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import settings

DEFAULT_INNODB_LOCK_WAIT_TIMEOUT = 2

# Creates the DATABASE URL using the credentials from config.py
DATABASE_URL = f"mysql+aiomysql://{settings.DB_USER}:{settings.DB_PASSWORD}@{settings.DB_HOST}:{settings.DB_PORT}/{settings.DB_NAME}"


def register_lock_wait_timeout(
    async_engine: AsyncEngine,
    timeout_seconds: int = DEFAULT_INNODB_LOCK_WAIT_TIMEOUT,
) -> None:
    """
    Registers a physical connection listener on `async_engine.sync_engine`
    to enforce UTC session timezone and InnoDB row lock wait timeout.
    """

    @event.listens_for(async_engine.sync_engine, "connect")
    def _set_mysql_session_defaults(dbapi_connection, connection_record) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("SET SESSION time_zone = '+00:00'")
            cursor.execute(
                f"SET SESSION innodb_lock_wait_timeout = {int(timeout_seconds)}"
            )
        finally:
            cursor.close()


# Creates the async engine for MySQL
engine = create_async_engine(
    DATABASE_URL,
    echo=False,
)
register_lock_wait_timeout(engine)

# Creates async session maker
AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False
)


# Dependency function for FastAPI
async def get_db():
    """
    FastAPI dependency that provides an asynchronous database session.
    Currently not in use, but ready to be if necessary.

    Yields:
        AsyncSession: An active SQLAlchemy async database session.

    Note:
        Ensures the session is properly closed after request execution,
        even if exceptions occur.
    """
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()


# Database connection function
async def check_database_connection() -> tuple[bool, str | None]:
    """
    Check if database is connected by running a simple query.

    Returns:
        tuple: (is_connected: bool, error_message: str | None)
    """
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return True, None
    except Exception as e:
        return False, str(e)
