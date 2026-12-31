"""Import original Facepunch pages and files from the Internet Archive."""

from __future__ import annotations

import json
from datetime import UTC
from datetime import date
from datetime import datetime
from email.utils import parsedate_to_datetime
from itertools import islice
from time import sleep
from typing import TYPE_CHECKING
from typing import TypedDict
from typing import Unpack
from urllib.parse import unquote_plus

import httpx
from django.core.management.base import BaseCommand
from django.core.management.base import CommandError

from facepunch.capture import import_snapshot
from facepunch.capture import retry_assets
from facepunch.http import ARCHIVE_HOSTS
from facepunch.http import SITES
from facepunch.http import RateLimitedError
from facepunch.http import archive_location
from facepunch.http import download
from facepunch.models import FacepunchSnapshot

if TYPE_CHECKING:
    from collections.abc import Iterator

    from django.core.management.base import CommandParser

CDX = "https://web.archive.org/cdx/search/cdx"


class WaybackOptions(TypedDict):
    """Options for historical imports."""

    platform: list[str] | None
    from_date: str | None
    to_date: str | None
    limit: int | None
    retry_partial: bool
    no_wait: bool


def _retry_delay(exc: Exception, attempt: int) -> int:
    delay = min(60 * 2 ** min(attempt, 3), 300)
    if isinstance(exc, RateLimitedError) and exc.retry_after:
        value = exc.retry_after.strip()
        if value.isdecimal():
            return max(delay, int(value))
        try:
            until = parsedate_to_datetime(value)
            if until.tzinfo is None:
                until = until.replace(tzinfo=UTC)
            return max(delay, int((until - datetime.now(UTC)).total_seconds()) + 1)
        except TypeError, ValueError, OverflowError:
            pass
    return delay


def _index_page(data: bytes) -> tuple[list, str]:
    rows = json.loads(data)
    if rows == []:
        return [], ""
    if not isinstance(rows, list) or rows[0] != ["timestamp", "original"]:
        msg = "Unexpected Wayback CDX response"
        raise ValueError(msg)
    key = ""
    if len(rows) >= 3 and rows[-2] == []:
        # CDX returns an already URL-encoded resume key after an empty row.
        token = rows[-1]
        if (
            not isinstance(token, list)
            or len(token) != 1
            or not isinstance(token[0], str)
        ):
            msg = "Unexpected Wayback resume key"
            raise ValueError(msg)
        key = unquote_plus(token[0])
        rows = rows[:-2]
    return rows[1:], key


def _captures(
    client: httpx.Client,
    platform: str,
    options: WaybackOptions,
) -> Iterator[list]:
    params = httpx.QueryParams(
        url=SITES[platform],
        output="json",
        fl="timestamp,original",
        filter=["statuscode:200", "mimetype:text/html"],
        collapse="timestamp:14",
        limit=min(options["limit"] or 1000, 1000),
        showResumeKey="true",
    )
    for key, value in (("from", options["from_date"]), ("to", options["to_date"])):
        if value:
            params = params.set(key, value)
    seen = set()
    while True:
        data, _ = download(client, f"{CDX}?{params}", hosts=ARCHIVE_HOSTS)
        rows, resume = _index_page(data)
        yield from rows
        if not resume:
            return
        if resume in seen:
            msg = "Wayback repeated a resume key"
            raise ValueError(msg)
        seen.add(resume)
        params = params.set("resumeKey", resume)


def _parse_row(platform: str, row: list) -> tuple[datetime, str]:
    if (
        not isinstance(row, list)
        or len(row) != 2
        or not all(isinstance(s, str) for s in row)
    ):
        msg = "Malformed Wayback capture"
        raise ValueError(msg)
    timestamp, original = row
    url = httpx.URL(original)
    if (
        len(timestamp) != 14
        or not timestamp.isdecimal()
        or url.scheme not in {"https", "http"}
        or url.path != "/"
        or url.copy_with(scheme="https", path="/") != httpx.URL(SITES[platform])
    ):
        msg = f"Unexpected Wayback capture for {platform}"
        raise ValueError(msg)
    return datetime.strptime(timestamp, "%Y%m%d%H%M%S").replace(tzinfo=UTC), original


def _date_bound(value: str | None, *, last: bool) -> date:
    if value is None:
        return date.max if last else date.min
    try:
        if len(value) == 4 and value.isdecimal():
            return date(int(value), 12, 31) if last else date(int(value), 1, 1)
        if len(value) == 8 and value.isdecimal():
            return date.fromisoformat(value)
    except ValueError as exc:
        raise CommandError(str(exc)) from exc
    msg = "Use YYYY or YYYYMMDD for --from and --to."
    raise CommandError(msg)


def _restore(
    client: httpx.Client,
    platform: str,
    row: list,
    *,
    retry_partial: bool,
) -> FacepunchSnapshot:
    captured_at, original = _parse_row(platform, row)
    snapshot = FacepunchSnapshot.objects.filter(
        platform=platform,
        captured_at=captured_at,
    ).first()
    if snapshot:
        if not snapshot.archive_url:
            msg = "A non-Wayback capture already exists at that time"
            raise ValueError(msg)
        retry_assets(snapshot, client, retry_partial=retry_partial)
        return snapshot

    url = archive_location(captured_at, original)
    html, mime = download(client, url, hosts=ARCHIVE_HOSTS, exact_capture=True)
    if not html or mime not in {"text/html", "application/xhtml+xml"}:
        msg = "Wayback did not return an HTML page"
        raise ValueError(msg)
    return import_snapshot(
        platform=platform,
        captured_at=captured_at,
        html=html,
        client=client,
        archive_url=url,
        source_url=original,
    )


class Command(BaseCommand):
    """Backfill historical snapshots without substituting current files."""

    help = "Import Internet Archive snapshots of the Facepunch drops pages."

    def add_arguments(self, parser: CommandParser) -> None:
        """Register platform and date filters for the CDX index."""
        parser.add_argument(
            "--platform",
            choices=SITES,
            action="append",
            help="Limit to one or more platforms.",
        )
        parser.add_argument(
            "--from",
            dest="from_date",
            help="First capture date (YYYY or YYYYMMDD).",
        )
        parser.add_argument(
            "--to",
            dest="to_date",
            help="Last capture date (YYYY or YYYYMMDD).",
        )
        parser.add_argument(
            "--limit",
            type=int,
            help="Process at most this many captures per platform.",
        )
        parser.add_argument(
            "--retry-partial",
            action="store_true",
            help="Retry previously incomplete archived files.",
        )
        parser.add_argument(
            "--no-wait",
            action="store_true",
            help="Exit on a temporary Wayback outage.",
        )

    def _platform(
        self,
        client: httpx.Client,
        platform: str,
        options: WaybackOptions,
    ) -> int:
        failures = 0
        for row in islice(_captures(client, platform, options), options["limit"]):
            try:
                snapshot = _restore(
                    client,
                    platform,
                    row,
                    retry_partial=options["retry_partial"],
                )
            except RateLimitedError, httpx.ConnectError, httpx.TimeoutException:
                raise
            except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
                failures += 1
                self.stderr.write(f"{platform} {row!r}: {exc}")
                continue
            missing = sum(
                1
                for asset in snapshot.assets.all()
                if asset.error
                or not asset.file
                or not asset.file.storage.exists(asset.file.name)
            )
            failures += missing
            for asset in snapshot.assets.exclude(error="").order_by("pk"):
                self.stderr.write(f"Snapshot {snapshot.pk}, {asset.url}: {asset.error}")
            if error := snapshot.content.get("stats_error"):
                failures += 1
                self.stderr.write(
                    f"Snapshot {snapshot.pk}: statistics unavailable ({error})",
                )
            self.stdout.write(
                f"{platform} {snapshot.captured_at}: snapshot {snapshot.pk}, {missing} failed assets",
            )
        return failures

    def handle(self, *_args: str, **options: Unpack[WaybackOptions]) -> None:
        """Read the entire index or a limited slice, continuing past missing captures.

        Raises:
            CommandError: If a lookup or download failed, or Wayback rate-limited the run.
        """
        if options["limit"] is not None and options["limit"] < 1:
            msg = "--limit must be a positive number."
            raise CommandError(msg)
        if _date_bound(options["from_date"], last=False) > _date_bound(
            options["to_date"],
            last=True,
        ):
            msg = "--from cannot be later than --to."
            raise CommandError(msg)
        failures = 0
        with httpx.Client(timeout=60) as client:
            for platform in dict.fromkeys(options["platform"] or SITES):
                attempt = 0
                while True:
                    try:
                        failures += self._platform(client, platform, options)
                        break
                    except (
                        RateLimitedError,
                        httpx.ConnectError,
                        httpx.TimeoutException,
                    ) as exc:
                        url = (
                            f" at {exc.request.url}"
                            if isinstance(exc, httpx.RequestError)
                            else ""
                        )
                        message = f"{platform}: {type(exc).__name__}{url}: {exc}"
                        if options["no_wait"]:
                            msg_0 = f"{message}. Rerun to retry."
                            raise CommandError(msg_0) from exc
                        delay = _retry_delay(exc, attempt)
                        self.stderr.write(
                            f"{message}. Waiting {delay} seconds before resuming; Ctrl+C to stop.",
                        )
                        sleep(delay)
                        attempt += 1
                    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
                        self.stderr.write(
                            f"{platform}: CDX lookup failed: {type(exc).__name__}: {exc}",
                        )
                        failures += 1
                        break
        if failures:
            msg = (
                f"{failures} downloads or lookups failed. Rerun to retry; "
                "use --retry-partial to retry incomplete responses."
            )
            raise CommandError(msg)
