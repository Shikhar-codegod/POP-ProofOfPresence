"""Celery worker package for asynchronous POP evaluations and scheduled Beat jobs."""

import workers.tasks  # noqa: F401
from workers.celery_app import celery_app

__all__ = ["celery_app"]
