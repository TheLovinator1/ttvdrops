from celery import shared_task
from django.core.management import call_command


@shared_task
def capture_overwatch() -> None:
    """Capture the rewards guide even before Twitch campaign imports arrive."""
    call_command("import_overwatch", active_only=True)


@shared_task
def relink_overwatch() -> None:
    """Recheck archives captured before their Twitch campaigns were imported."""
    call_command("link_overwatch", unlinked=True)
