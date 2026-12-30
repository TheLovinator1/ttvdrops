"""Match previously captured pages, including campaigns that arrived later."""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import TypedDict
from typing import Unpack

from django.core.management.base import BaseCommand
from django.core.management.base import CommandError
from django.db import transaction

from core.cache import bump_version
from facepunch.links import match_campaigns
from facepunch.links import unlinked_with_candidates
from facepunch.models import FacepunchSnapshot

if TYPE_CHECKING:
    from django.core.management.base import CommandParser


class LinkOptions(TypedDict):
    """Options for the archive reconciliation command."""

    snapshot: int | None
    campaign: str
    unlinked: bool


class Command(BaseCommand):
    """Recheck snapshots or link one to a specific campaign."""

    help = "Match Facepunch snapshots to Rust campaigns and rewards."

    def add_arguments(self, parser: CommandParser) -> None:
        """Register snapshot selection and optional manual override."""
        selection = parser.add_mutually_exclusive_group()
        selection.add_argument(
            "--snapshot",
            type=int,
            help="Recheck one snapshot by ID.",
        )
        selection.add_argument(
            "--unlinked",
            action="store_true",
            help="Only check snapshots with no linked campaign.",
        )
        parser.add_argument(
            "--campaign",
            default="",
            help="Platform campaign ID (requires --snapshot).",
        )

    def handle(self, *_args: str, **options: Unpack[LinkOptions]) -> None:
        """Apply automatic or manual associations.

        Raises:
            CommandError: If a requested snapshot or platform campaign is missing.
        """
        snapshot_id = options["snapshot"]
        campaign_id = options["campaign"]
        if campaign_id and snapshot_id is None:
            msg = "--campaign requires --snapshot."
            raise CommandError(msg)
        snapshots = FacepunchSnapshot.objects.defer("html")
        if snapshot_id is not None:
            snapshots = snapshots.filter(pk=snapshot_id)
        if options["unlinked"]:
            snapshots = unlinked_with_candidates(snapshots)
        checked = matched = 0
        for snapshot in snapshots.iterator(chunk_size=100):
            checked += 1
            if match_campaigns(snapshot, campaign_id):
                matched += 1
        if snapshot_id is not None and not checked:
            msg = "Snapshot not found."
            raise CommandError(msg)
        if campaign_id and not matched:
            msg = "Campaign not found for this platform."
            raise CommandError(msg)
        if matched:
            transaction.on_commit(lambda: bump_version("facepunch"))
        self.stdout.write(f"Matched {matched} of {checked} snapshots.")
