"""Capture known campaign detail pages without executing publisher code."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import httpx
from django.conf import settings
from django.core.management.base import BaseCommand
from django.core.management.base import CommandError
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from core.archive_http import PAGE_LIMIT
from core.archive_http import RateLimitedError
from publishers.capture import capture
from publishers.capture import retry_assets
from publishers.capture import store
from publishers.extract import extract
from publishers.http import USER_AGENT
from publishers.http import ExcludedError
from publishers.http import PublicClient
from publishers.inventory import candidate_refs
from publishers.inventory import candidates
from publishers.inventory import related_sources
from publishers.inventory import report_sources
from publishers.links import link
from publishers.models import Snapshot
from publishers.sources import Publisher
from publishers.sources import resolve

if TYPE_CHECKING:
    from django.core.management.base import CommandParser
    from django.db.models import QuerySet

    from publishers.inventory import Candidate
    from publishers.sources import Source


def _read(path: Path) -> bytes:
    with Path(path).open("rb") as handle:
        raw = handle.read(PAGE_LIMIT + 1)
    if not raw or len(raw) > PAGE_LIMIT:
        msg = f"{path} is empty or over the {PAGE_LIMIT:,}-byte page limit"
        raise CommandError(msg)
    return raw


def _local(source: Source, options: dict) -> tuple[Snapshot, bool]:
    captured = (
        parse_datetime(options["captured_at"])
        if options["captured_at"]
        else timezone.now()
    )
    if not captured or timezone.is_naive(captured):
        msg = "--captured-at must be an ISO 8601 timestamp with timezone."
        raise CommandError(msg)
    archive_url = options["archive_url"] or ""
    if archive_url and (
        urlsplit(archive_url).netloc != "web.archive.org"
        or not archive_url.startswith("https://web.archive.org/web/")
        or len(archive_url) > 2048
    ):
        msg = "Expected an HTTPS Wayback replay URL."
        raise CommandError(msg)
    if bool(source.body_url) != bool(options["body"]):
        msg = "Supply --body with Warships metadata only."
        raise CommandError(msg)
    body = _read(options["body"]) if options["body"] else b""
    return store(
        extract(source, _read(options["file"]), body),
        captured_at=captured,
        final_url=source.endpoint,
        body_url=source.body_url,
        archive_url=archive_url,
    )


class Command(BaseCommand):
    """Import, retry or reconcile publisher archives."""

    help = "Archive distinct public articles from campaign URLs, reports or saved responses."

    def add_arguments(self, parser: CommandParser) -> None:
        """Register discovery, offline import, and recovery options."""
        parser.add_argument("--publisher", choices=Publisher.values)
        action = parser.add_mutually_exclusive_group()
        action.add_argument("--url", help="One supported campaign details URL.")
        action.add_argument(
            "--retry",
            help="Retry missing files for a snapshot ID or all.",
        )
        action.add_argument(
            "--relink",
            action="store_true",
            help="Match stored captures without fetching pages.",
        )
        action.add_argument(
            "--reports",
            action="store_true",
            help="Include URLs in the hostname reports.",
        )
        parser.add_argument(
            "--report-dir",
            type=Path,
            default=settings.BASE_DIR / "docs/campaign-urls/sites",
        )
        parser.add_argument("--file", type=Path, help="Local response for --url.")
        parser.add_argument(
            "--body",
            type=Path,
            help="Local HTML fragment for Warships --file.",
        )
        parser.add_argument(
            "--captured-at",
            help="Local capture timestamp with timezone.",
        )
        parser.add_argument("--archive-url", help="Wayback provenance for --file.")
        parser.add_argument(
            "--no-media",
            action="store_true",
            help="Defer all media downloads.",
        )
        parser.add_argument(
            "--recent",
            action="store_true",
            help="Only campaigns ending within the past week or later.",
        )
        parser.add_argument(
            "--new-only",
            action="store_true",
            help="Skip previously archived article IDs.",
        )
        parser.add_argument(
            "--limit",
            type=int,
            help="Maximum number of distinct documents.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="List planned work without fetching or saving.",
        )

    def handle(self, *_args, **options) -> None:
        """Run independently recoverable imports and report partial results.

        Raises:
            CommandError: Invalid options, a failed single import, or a partial batch.
        """
        saved_metadata = any(
            options[key] for key in ("body", "captured_at", "archive_url")
        )
        if (options["file"] and not options["url"]) or (
            not options["file"] and saved_metadata
        ):
            msg = "A saved import needs --url and --file."
            raise CommandError(msg)
        if options["limit"] is not None and options["limit"] < 1:
            msg = "--limit must be positive."
            raise CommandError(msg)
        if options["retry"] and options["no_media"]:
            msg = "--retry requires media downloads."
            raise CommandError(msg)
        try:
            with httpx.Client(timeout=30, headers={"User-Agent": USER_AGENT}) as http:
                self._run(PublicClient(http), options)
        except (ValueError, httpx.HTTPError, httpx.InvalidURL, OSError) as exc:
            raise CommandError(str(exc)) from exc

    def _run(self, client: PublicClient, options: dict) -> None:
        site = Publisher(options["publisher"]) if options["publisher"] else None
        snapshots = Snapshot.objects.defer("html", "raw_json")
        if site:
            snapshots = snapshots.filter(publisher=site)
        if options["retry"]:
            self._retry(client, snapshots, options)
            return
        work = candidates(site, recent=options["recent"])
        if options["relink"]:
            for snapshot in snapshots[: options["limit"]]:
                if options["dry_run"]:
                    self.stdout.write(str(snapshot))
                else:
                    count = link(
                        snapshot,
                        candidate_refs(work, snapshot.publisher, snapshot.source_key),
                    )
                    self.stdout.write(f"Snapshot {snapshot.pk}: {count} matches.")
            return
        work = self._discover(work, site, options)
        seen = set(work)
        if options["new_only"]:
            for key in (
                snapshots.order_by().values_list("source_key", flat=True).distinct()
            ):
                seen.add(key)
                work.pop(key, None)
        self._process(client, work, seen, options)

    def _retry(
        self,
        client: PublicClient,
        snapshots: QuerySet[Snapshot],
        options: dict,
    ) -> None:
        retry = options["retry"]
        if retry != "all":
            snapshots = snapshots.filter(pk=int(retry))
            if not snapshots.exists():
                msg = "Snapshot not found."
                raise CommandError(msg)
        else:
            snapshots = snapshots.filter(assets__file="").distinct()
        failed = 0
        for snapshot in snapshots[: options["limit"]]:
            count = 0 if options["dry_run"] else retry_assets(snapshot, client)
            self.stdout.write(
                f"Snapshot {snapshot.pk}: {count} missing — {snapshot.title}",
            )
            failed += count
        if failed:
            msg = f"{failed} missing files remain."
            raise CommandError(msg)

    def _discover(
        self,
        work: dict[str, tuple[Source, list[Candidate]]],
        site: Publisher | None,
        options: dict,
    ) -> dict:
        if options["url"]:
            source = resolve(options["url"])
            if not source or (site and site != source.publisher):
                msg = "Unsupported campaign details URL or publisher."
                raise CommandError(msg)
            work = {
                source.key: (
                    source,
                    candidate_refs(work, source.publisher, source.key),
                ),
            }
        if options["reports"]:
            directory = options["report_dir"]
            if not directory.is_dir():
                msg = f"Missing hostname reports directory: {directory}"
                raise CommandError(msg)
            for source in report_sources(directory, site):
                work.setdefault(source.key, (source, []))
        return work

    def _process(
        self,
        client: PublicClient,
        work: dict[str, tuple[Source, list[Candidate]]],
        seen: set[str],
        options: dict,
    ) -> None:
        pending = list(work.values())[: options["limit"]]
        self.stdout.write(f"{len(pending)} distinct sources.")
        failed = skipped = created = 0
        index = 0
        while index < len(pending):
            source, refs = pending[index]
            index += 1
            if options["dry_run"]:
                self.stdout.write(
                    f"{source.publisher} ({len(refs)} candidates) {source.url}",
                )
                continue
            try:
                snapshot, added, matched, missing = self._import_one(
                    client,
                    source,
                    refs,
                    options,
                    work,
                )
            except RateLimitedError:
                raise
            except (ValueError, httpx.HTTPError, httpx.InvalidURL, OSError) as exc:
                if options["url"]:
                    raise
                if isinstance(exc, ExcludedError) or (
                    isinstance(exc, httpx.HTTPStatusError)
                    and exc.response.status_code in {401, 403, 404, 410}
                ):
                    skipped += 1
                else:
                    failed += 1
                self.stderr.write(f"{source.url}: {exc}")
                continue
            created += int(added)
            if not options["url"]:
                self._enqueue(snapshot, pending, seen, options)
            self.stdout.write(
                f"Snapshot {snapshot.pk} ({'new' if added else 'existing'}), {matched} matches, "
                f"{snapshot.assets.count()} files, {missing} failed — {snapshot.title}",
            )
            if missing:
                failed += 1
        if not options["dry_run"]:
            self.stdout.write(
                f"{created} new revisions, {skipped} unavailable, {failed} incomplete.",
            )
        if failed:
            msg = "Some captures failed. Retry missing media with import_publishers --retry all."
            raise CommandError(msg)

    def _import_one(
        self,
        client: PublicClient,
        source: Source,
        refs: list[Candidate],
        options: dict,
        work: dict[str, tuple[Source, list[Candidate]]],
    ) -> tuple[Snapshot, bool, int, int]:
        snapshot, added = (
            _local(source, options) if options["file"] else capture(source, client)
        )
        candidates_for_source = (
            refs
            if options["url"]
            else candidate_refs(work, source.publisher, source.key)
        )
        matched = link(snapshot, candidates_for_source)
        missing = 0 if options["no_media"] else retry_assets(snapshot, client)
        return snapshot, added, matched, missing

    def _enqueue(
        self,
        snapshot: Snapshot,
        pending: list[tuple[Source, list[Candidate]]],
        seen: set[str],
        options: dict,
    ) -> None:
        for related in related_sources(snapshot, recent=options["recent"]):
            if options["limit"] and len(pending) >= options["limit"]:
                break
            if related.key not in seen:
                seen.add(related.key)
                pending.append((related, []))
