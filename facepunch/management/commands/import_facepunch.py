"""Import current or locally saved Facepunch campaigns and retry failed files."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING
from typing import TypedDict
from typing import Unpack

import httpx
from django.core.management.base import BaseCommand
from django.core.management.base import CommandError
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from facepunch.capture import import_snapshot
from facepunch.capture import retry_assets
from facepunch.http import SITES
from facepunch.http import download
from facepunch.models import FacepunchSnapshot

if TYPE_CHECKING:
    from datetime import datetime

    from django.core.management.base import CommandParser


class ImportOptions(TypedDict):
    """Options for live, local and retry imports."""

    platform: str
    html: Path | None
    captured_at: str | None
    active_only: bool
    retry: int | None


def _capture_time(value: str | None) -> datetime:
    if value is None:
        return timezone.now()
    captured = parse_datetime(value)
    if captured is None or timezone.is_naive(captured):
        msg = "--captured-at must be an ISO 8601 datetime with a timezone."
        raise CommandError(msg)
    return captured


def _import(client: httpx.Client, options: ImportOptions) -> FacepunchSnapshot | None:
    platform = options["platform"]
    if options["retry"] is not None:
        if options["captured_at"]:
            msg = "--retry uses the saved capture time."
            raise CommandError(msg)
        snapshot = FacepunchSnapshot.objects.filter(
            pk=options["retry"],
            platform=platform,
        ).first()
        if snapshot is None:
            msg = "Snapshot not found for this platform."
            raise CommandError(msg)
        retry_assets(snapshot, client)
        return snapshot

    captured_at = _capture_time(options["captured_at"])
    path = options["html"]
    if path:
        html = path.read_bytes()
    else:
        url = SITES[platform]
        html, mime = download(client, url, hosts=frozenset({httpx.URL(url).host}))
        if mime and mime not in {"text/html", "application/xhtml+xml"}:
            msg = f"Expected a Facepunch HTML page, got {mime}."
            raise CommandError(msg)
    return import_snapshot(
        platform=platform,
        captured_at=captured_at,
        html=html,
        client=client,
        live=not path,
        active_only=options["active_only"],
    )


class Command(BaseCommand):
    """Archive a public campaign page without running its scripts."""

    help = "Archive a live or locally saved Facepunch drops page and its media."

    def add_arguments(self, parser: CommandParser) -> None:
        """Register the platform, source and optional capture timestamp."""
        parser.add_argument("platform", choices=SITES)
        source = parser.add_mutually_exclusive_group()
        source.add_argument("--html", type=Path, help="Import a saved HTML file.")
        source.add_argument(
            "--retry",
            type=int,
            help="Retry missing files for a snapshot ID.",
        )
        source.add_argument(
            "--active-only",
            action="store_true",
            help="Skip pages without drops.",
        )
        parser.add_argument(
            "--captured-at",
            help="Capture time in ISO 8601 format (default: now).",
        )

    def handle(self, *_args: str, **options: Unpack[ImportOptions]) -> None:
        """Run the import and report partial results.

        Raises:
            CommandError: If the page, statistics or files could not be captured.
        """
        try:
            with httpx.Client(timeout=60) as client:
                snapshot = _import(client, options)
        except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError) as exc:
            raise CommandError(str(exc)) from exc

        if snapshot is None:
            self.stdout.write(f"No {options['platform']} drops to archive.")
            return
        failures = snapshot.assets.exclude(error="").count()
        self.stdout.write(
            f"Snapshot {snapshot.pk} ({snapshot.captured_at.isoformat()}): "
            f"{snapshot.assets.count()} assets, {failures} failed.",
        )
        if failures:
            msg = f"Retry missing files with import_facepunch {snapshot.platform} --retry {snapshot.pk}."
            raise CommandError(msg)
        if snapshot.content.get("stats_error") and options["retry"] is None:
            msg = f"Saved the page, but statistics were unavailable: {snapshot.content['stats_error']}"
            raise CommandError(msg)
