from celery import shared_task
from django.core.management import call_command


@shared_task
def capture_facepunch(platform: str) -> None:
    """Capture each site's campaign independently, even before API imports arrive."""
    call_command("import_facepunch", platform, active_only=True)


@shared_task
def relink_facepunch() -> None:
    """Recheck archives captured before their campaigns were imported."""
    call_command("link_facepunch", unlinked=True)
