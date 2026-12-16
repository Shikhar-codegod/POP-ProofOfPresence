"""Centralized Celery application configuration and Beat schedule definitions."""

from __future__ import annotations

from datetime import timedelta
from urllib.parse import urlparse, urlunparse

from celery import Celery
from celery.schedules import crontab

from app.core.config import settings


def derive_result_backend_url(redis_url: str) -> str:
    """Derive a dedicated Redis DB (/1) result backend URI from REDIS_URL when unset."""
    parsed = urlparse(redis_url)
    if parsed.scheme not in ("redis", "rediss"):
        return redis_url
    new_path = "/1" if parsed.path in ("", "/", "/0") else parsed.path
    return urlunparse(parsed._replace(path=new_path))


broker_url = settings.CELERY_BROKER_URL or settings.REDIS_URL
result_backend_url = settings.CELERY_RESULT_BACKEND or derive_result_backend_url(settings.REDIS_URL)

celery_app = Celery(
    "pop_workers",
    broker=broker_url,
    backend=result_backend_url,
    include=["workers.tasks"],
)

celery_app.conf.update(
    timezone="UTC",
    enable_utc=True,
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    task_track_started=True,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    broker_connection_retry_on_startup=True,
    result_expires=86400,
    task_always_eager=settings.CELERY_TASK_ALWAYS_EAGER,
    task_eager_propagates=False,
    beat_schedule={
        "pop-hourly-centre-evaluations": {
            "task": "workers.evaluate_hourly_centres",
            "schedule": crontab(minute=settings.CELERY_HOURLY_MINUTE),
            "options": {"expires": 3300},
        },
        "pop-daily-centre-evaluations": {
            "task": "workers.evaluate_daily_centres",
            "schedule": crontab(
                hour=settings.CELERY_DAILY_HOUR_UTC,
                minute=settings.CELERY_DAILY_MINUTE_UTC,
            ),
            "options": {"expires": 82800},
        },
        "pop-periodic-camera-health": {
            "task": "workers.evaluate_all_camera_health",
            "schedule": timedelta(minutes=settings.CAMERA_HEALTH_EVALUATION_MINUTES),
            "options": {"expires": max(60, settings.CAMERA_HEALTH_EVALUATION_MINUTES * 60 - 15)},
        },
    },
)
