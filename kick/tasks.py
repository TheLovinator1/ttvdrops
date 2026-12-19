from __future__ import annotations

import logging

from celery import shared_task
from django.core.management import call_command

logger = logging.getLogger("ttvdrops.tasks")


@shared_task(bind=True, max_retries=3, default_retry_delay=120)
def import_kick_drops(self) -> None:  # ruff:ignore[unannotated-parameter]
    """Fetch and upsert Kick drop campaigns from the public API."""
    try:
        call_command("import_kick_drops")
    except Exception as exc:
        raise self.retry(exc=exc) from exc


@shared_task
def download_all_kick_images(*, force: bool = False) -> None:
    """Download missing Kick images, or refresh all of them when force=True."""
    call_command("download_kick_images", force=force)
