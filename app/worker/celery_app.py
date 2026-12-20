import os
from urllib.parse import quote_plus

from celery import Celery


def _build_redis_url() -> str:
    explicit_url = os.getenv("REDIS_URL")
    if explicit_url:
        return explicit_url

    host = os.getenv("REDIS_HOST", "localhost")
    port = os.getenv("REDIS_PORT", "6379")
    password = os.getenv("REDIS_PASSWORD", "")
    db = os.getenv("REDIS_CELERY_DB", "1")

    if password:
        encoded_password = quote_plus(password)
        return f"redis://:{encoded_password}@{host}:{port}/{db}"
    return f"redis://{host}:{port}/{db}"

REDIS_CELERY_URL = _build_redis_url()

celery_app = Celery(
    "booking_engine",
    broker=REDIS_CELERY_URL,
    backend=REDIS_CELERY_URL,
    include=["app.worker.tasks.waitlist_tasks"],
)

celery_app.conf.update(
    timezone="UTC",
    enable_utc=True,
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    task_default_queue="waitlist",
    task_ignore_result=True,
    beat_schedule={
        "expire-overdue-waitlist-offers-every-minute": {
            "task": "app.worker.tasks.waitlist_tasks.expire_overdue_offers_task",
            "schedule": 60.0,
        },
    },
)