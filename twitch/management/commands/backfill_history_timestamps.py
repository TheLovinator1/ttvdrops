"""Backdate existing history events using their source-file timestamps."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.core.management.base import BaseCommand
from django.db.models import Q
from pghistory.models import Context

from twitch.history_timestamps import backdate_context_events
from twitch.history_timestamps import parse_context_timestamp

if TYPE_CHECKING:
    from django.core.management.base import CommandParser


class Command(BaseCommand):
    """Correct history timestamps for events imported before the fix."""

    help = (
        "Set pgh_created_at on existing history events from their context's "
        "source_timestamp or source_file filename."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        """Register command arguments."""
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Count contexts that would be updated without changing anything.",
        )

    def handle(self, *_args: str, **options: object) -> None:
        """Run the backfill."""
        dry_run: bool = bool(options.get("dry_run"))
        updated_events: int = 0
        updated_contexts: int = 0

        contexts = (
            Context.objects
            .filter(
                Q(metadata__has_key="source_file")
                | Q(metadata__has_key="source_timestamp"),
            )
            .only("id", "metadata")
            .iterator(chunk_size=1000)
        )
        for context in contexts:
            timestamp = parse_context_timestamp(context.metadata)
            if timestamp is None:
                continue
            updated_contexts += 1
            if not dry_run:
                updated_events += backdate_context_events(context, timestamp)
                timestamp_iso: str = timestamp.isoformat()
                if context.metadata.get("source_timestamp") != timestamp_iso:
                    context.metadata["source_timestamp"] = timestamp_iso
                    context.save(update_fields=["metadata"])

        prefix: str = "Would update" if dry_run else "Updated"
        self.stdout.write(
            self.style.SUCCESS(
                f"{prefix} {updated_contexts} context(s)"
                + ("" if dry_run else f" and {updated_events} event(s)"),
            ),
        )
