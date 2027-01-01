"""Stagger live requests, keeping offline reconciliation off the fetch queue."""

from celery import shared_task
from django.core.management import call_command

from publishers.sources import LIVE_PUBLISHERS
from publishers.sources import Publisher


@shared_task
def capture_publisher(publisher: str) -> None:
    """Refresh active or recently ended campaigns once per distinct public page."""
    if Publisher(publisher) in LIVE_PUBLISHERS:
        call_command("import_publishers", publisher=publisher, recent=True)


@shared_task
def relink_publishers() -> None:
    """Match new platform imports against already archived announcements."""
    call_command("import_publishers", relink=True)
