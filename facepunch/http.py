"""Bounded public page and asset requests for the Facepunch archive."""

from __future__ import annotations

import logging
import re
from http import HTTPStatus
from time import sleep
from typing import TYPE_CHECKING

import httpx

if TYPE_CHECKING:
    from datetime import datetime

SITES = {name: f"https://{name}.facepunch.com/" for name in ("kick", "twitch")}
ARCHIVE_HOST = "web.archive.org"
PAGE_LIMIT = 4 * 1024 * 1024
ASSET_LIMIT = 64 * 1024 * 1024

# Saved HTML, CDX results and redirects are all external input. Only contact
# campaign origins and the CDNs used by the pages. Wayback never leaves its host.
ASSET_HOSTS = frozenset({
    "twitch.facepunch.com",
    "kick.facepunch.com",
    "files.facepunch.com",
    "rust.facepunch.com",
    "cdn.facepunch.com",
    "assets.facepunch.com",
    "static-cdn.jtvnw.net",
    "images.kick.com",
    "files.kick.com",
    "fonts.googleapis.com",
    "cdn.jsdelivr.net",
})
ARCHIVE_HOSTS = frozenset({ARCHIVE_HOST})


class RateLimitedError(ValueError):
    """Stop a backfill instead of continuing to send requests after a 429."""

    def __init__(self, message: str, retry_after: str | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def archive_location(captured_at: datetime, original: str) -> str:
    """Return a raw Wayback replay URL without the toolbar or rewritten links."""
    return f"https://{ARCHIVE_HOST}/web/{captured_at:%Y%m%d%H%M%S}id_/{original}"


def _check_destination(url: httpx.URL, hosts: frozenset[str]) -> None:
    if url.scheme != "https" or url.host not in hosts or url.port or url.userinfo:
        msg = f"Disallowed archive destination: {url.host}"
        raise ValueError(msg)


def _read(response: httpx.Response, limit: int) -> bytes:
    if response.status_code == HTTPStatus.TOO_MANY_REQUESTS:
        retry_after = response.headers.get("retry-after")
        msg = f"{response.url} returned HTTP 429"
        if retry_after:
            msg += f" (Retry-After: {retry_after})"
        raise RateLimitedError(msg, retry_after)
    response.raise_for_status()
    expected_size = None
    if response.status_code == HTTPStatus.PARTIAL_CONTENT:
        match = re.fullmatch(
            r"bytes 0-(\d+)/(\d+)",
            response.headers.get("content-range", ""),
        )
        if not match or int(match[1]) + 1 != int(match[2]):
            msg = (
                "Expected a complete download, got a partial response"
                f" (Content-Range: {response.headers.get('content-range', 'missing')})"
            )
            raise ValueError(msg)
        expected_size = int(match[2])
        if expected_size > limit:
            msg = f"Download exceeds {limit:,} bytes"
            raise ValueError(msg)
    elif response.status_code != HTTPStatus.OK:
        msg = f"Expected a complete download, got HTTP {response.status_code}"
        raise ValueError(msg)
    data = bytearray()
    for chunk in response.iter_bytes(chunk_size=65536):
        if len(data) + len(chunk) > limit:
            msg = f"Download exceeds {limit:,} bytes"
            raise ValueError(msg)
        data.extend(chunk)
    if expected_size is not None and len(data) != expected_size:
        msg = "Partial response length does not match Content-Range"
        raise ValueError(msg)
    return bytes(data)


def download(
    client: httpx.Client,
    url: str,
    *,
    hosts: frozenset[str],
    limit: int = PAGE_LIMIT,
    exact_capture: bool = False,
    rate_limits: dict[str, str] | None = None,
) -> tuple[bytes, str]:
    """Fetch a response, retrying transient Wayback connection failures.

    Returns:
        Decoded bytes and the MIME type.
    """
    for delay in (5, 15, 30) if hosts == ARCHIVE_HOSTS else ():
        try:
            return _download_once(
                client,
                url,
                hosts=hosts,
                limit=limit,
                exact_capture=exact_capture,
                rate_limits=rate_limits,
            )
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            logging.getLogger(__name__).warning(
                "Wayback request failed for %s: %s: %s; retrying in %s seconds",
                exc.request.url,
                type(exc).__name__,
                exc,
                delay,
            )
            sleep(delay)
    return _download_once(
        client,
        url,
        hosts=hosts,
        limit=limit,
        exact_capture=exact_capture,
        rate_limits=rate_limits,
    )


def _download_once(
    client: httpx.Client,
    url: str,
    *,
    hosts: frozenset[str],
    limit: int,
    exact_capture: bool,
    rate_limits: dict[str, str] | None,
) -> tuple[bytes, str]:
    """Fetch a whole response, checking every redirect before following it.

    Returns:
        Decoded bytes and the MIME type without parameters.

    Raises:
        ValueError: If the redirect chain is too long or changes capture time.
        RateLimitedError: If this host has asked us to stop requests.
    """
    target = httpx.URL(url)
    for _ in range(6):
        _check_destination(target, hosts)
        if rate_limits and target.host in rate_limits:
            raise RateLimitedError(rate_limits[target.host])
        if (
            exact_capture
            and target.path.split("/", 3)[:3] != httpx.URL(url).path.split("/", 3)[:3]
        ):
            msg = "Wayback redirected to a different capture"
            raise ValueError(msg)
        with client.stream("GET", target, follow_redirects=False) as response:
            if response.has_redirect_location:
                target = response.url.join(response.headers["location"])
                continue
            mime = (
                response.headers
                .get("content-type", "")
                .partition(";")[0]
                .strip()
                .lower()
            )
            try:
                return _read(response, limit), mime[:255]
            except RateLimitedError as exc:
                if rate_limits is not None:
                    rate_limits[target.host] = str(exc)
                raise
    msg = "Too many redirects"
    raise ValueError(msg)
