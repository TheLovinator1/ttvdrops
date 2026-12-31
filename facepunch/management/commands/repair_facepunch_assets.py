"""Retry missing files in previously saved Facepunch snapshots."""

from __future__ import annotations

from time import sleep
from typing import TYPE_CHECKING

import httpx
from django.core.management.base import BaseCommand
from django.core.management.base import CommandError

from facepunch.capture import retry_assets
from facepunch.http import RateLimitedError
from facepunch.management.commands.import_facepunch_wayback import _retry_delay
from facepunch.models import FacepunchSnapshot

if TYPE_CHECKING:
    from django.core.management.base import CommandParser


class Command(BaseCommand):
    """Recover unavailable files without replacing saved media."""

    help = "Retry missing files in saved Facepunch captures."

    def add_arguments(self, parser: CommandParser) -> None:
        """Register an optional platform filter."""
        parser.add_argument("--platform", choices=("kick", "twitch"))

    def handle(self, *_args: str, **options: str | None) -> None:
        """Retry each snapshot that has missing or failed assets.

        Raises:
            CommandError: If some files remain unavailable.
        """
        snapshots = (
            FacepunchSnapshot.objects
            .filter(assets__isnull=False)
            .distinct()
            .order_by("pk")
        )
        if options["platform"]:
            snapshots = snapshots.filter(platform=options["platform"])
        failures = 0
        with httpx.Client(timeout=60) as client:
            for snapshot in snapshots.iterator(chunk_size=100):
                assets = list(snapshot.assets.all())
                if not any(
                    a.error or not a.file or not a.file.storage.exists(a.file.name)
                    for a in assets
                ):
                    continue
                attempt = 0
                while True:
                    try:
                        retry_assets(snapshot, client)
                        break
                    except (
                        RateLimitedError,
                        httpx.ConnectError,
                        httpx.TimeoutException,
                    ) as exc:
                        delay = _retry_delay(exc, attempt)
                        self.stderr.write(
                            f"Snapshot {snapshot.pk}: {type(exc).__name__}: {exc}. Waiting {delay} seconds; Ctrl+C to stop.",
                        )
                        sleep(delay)
                        attempt += 1
                missing = [
                    a
                    for a in snapshot.assets.all()
                    if a.error or not a.file or not a.file.storage.exists(a.file.name)
                ]
                for asset in missing:
                    self.stderr.write(
                        f"Snapshot {snapshot.pk}, {asset.url}: {asset.error or 'file missing'}",
                    )
                failures += len(missing)
                self.stdout.write(
                    f"Snapshot {snapshot.pk}: {len(missing)} files still unavailable",
                )
        if failures:
            msg = f"{failures} files remain unavailable. Rerun to retry."
            raise CommandError(msg)
