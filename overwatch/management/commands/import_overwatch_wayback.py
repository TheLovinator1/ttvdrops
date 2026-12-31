"""Import historical Overwatch rewards-guide pages and files from the Internet Archive."""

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

from overwatch.capture import import_snapshot
from overwatch.capture import retry_assets
from overwatch.http import ARCHIVE_HOSTS
from overwatch.http import SITES
from overwatch.http import RateLimitedError
from overwatch.http import archive_location
from overwatch.http import download
from overwatch.models import OverwatchSnapshot

if TYPE_CHECKING:
    from collections.abc import Iterator

    from django.core.management.base import CommandParser

CDX = "https://web.archive.org/cdx/search/cdx"
SITE = SITES["twitch"]


class WaybackOptions(TypedDict):
    """Options for historical imports."""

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
    options: WaybackOptions,
) -> Iterator[list]:
    params = httpx.QueryParams(
        url=SITE,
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


def _valid_original_url(original: str) -> bool:
    expected = httpx.URL(SITE)
    url = httpx.URL(original)
    if url.scheme not in {"https", "http"} or url.host != expected.host:
        return False
    if url.port or url.userinfo or url.query or url.fragment:
        return False
    return url.path.rstrip("/") == expected.path.rstrip("/")


def _parse_row(row: list) -> tuple[datetime, str]:
    if (
        not isinstance(row, list)
        or len(row) != 2
        or not all(isinstance(s, str) for s in row)
    ):
        msg = "Malformed Wayback capture"
        raise ValueError(msg)
    timestamp, original = row
    valid_timestamp = len(timestamp) == 14 and timestamp.isdecimal()
    if not valid_timestamp or not _valid_original_url(original):
        msg = "Unexpected Wayback capture for Overwatch"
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
    row: list,
    *,
    retry_partial: bool,
) -> OverwatchSnapshot:
    captured_at, original = _parse_row(row)
    snapshot = OverwatchSnapshot.objects.filter(captured_at=captured_at).first()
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
    snapshot = import_snapshot(
        captured_at=captured_at,
        html=html,
        client=client,
        archive_url=url,
        source_url=original,
    )
    if snapshot is None:
        msg = "Could not import the archived Overwatch guide."
        raise ValueError(msg)
    return snapshot


class Command(BaseCommand):
    """Backfill historical snapshots without substituting current files."""

    help = "Import Internet Archive snapshots of the Overwatch rewards guide."

    def add_arguments(self, parser: CommandParser) -> None:
        """Register date filters for the CDX index."""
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
            help="Process at most this many captures.",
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

    def _run(self, client: httpx.Client, options: WaybackOptions) -> int:
        failures = 0
        for row in islice(_captures(client, options), options["limit"]):
            try:
                snapshot = _restore(
                    client,
                    row,
                    retry_partial=options["retry_partial"],
                )
            except RateLimitedError, httpx.ConnectError, httpx.TimeoutException:
                raise
            except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
                failures += 1
                self.stderr.write(f"{row!r}: {exc}")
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
            self.stdout.write(
                f"{snapshot.captured_at}: snapshot {snapshot.pk}, {missing} failed assets",
            )
        return failures

    def handle(self, *_args: str, **options: Unpack[WaybackOptions]) -> None:
        """Read the CDX index, continuing past missing captures.

        Raises:
            CommandError: If options are invalid or downloads keep failing.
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
            attempt = 0
            while True:
                try:
                    failures += self._run(client, options)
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
                    message = f"{type(exc).__name__}{url}: {exc}"
                    if options["no_wait"]:
                        msg = f"{message}. Rerun to retry."
                        raise CommandError(msg) from exc
                    delay = _retry_delay(exc, attempt)
                    self.stderr.write(
                        f"{message}. Waiting {delay} seconds before resuming; Ctrl+C to stop.",
                    )
                    sleep(delay)
                    attempt += 1
                except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
                    self.stderr.write(f"CDX lookup failed: {type(exc).__name__}: {exc}")
                    failures += 1
                    break
        if failures:
            msg = (
                f"{failures} downloads or lookups failed. Rerun to retry; "
                "use --retry-partial to retry incomplete responses."
            )
            raise CommandError(msg)
