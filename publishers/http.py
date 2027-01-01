"""Anonymous, rate-aware requests restricted to each publisher's public origins."""

from __future__ import annotations

from http import HTTPStatus
from time import monotonic
from time import sleep
from urllib.robotparser import RobotFileParser

import httpx

from core.archive_http import ASSET_LIMIT
from core.archive_http import PAGE_LIMIT
from core.archive_http import fetch
from publishers.sources import ENDPOINT_HOSTS
from publishers.sources import MEDIA_HOSTS
from publishers.sources import Publisher

USER_AGENT = "TTVDrops/1.0 (+https://ttvdrops.org/)"


class ExcludedError(ValueError):
    """The publisher excludes this route from crawling."""


class PublicClient:
    """Reuse a connection, robots rules, and per-host throttles for one import."""

    def __init__(self, client: httpx.Client, *, interval: float = 0.35) -> None:
        self.client = client
        self.interval = interval
        self.rules: dict[str, RobotFileParser] = {}
        self.rate_limits: dict[str, str] = {}
        self.last_request: dict[str, float] = {}

    def _robots(self, host: str, hosts: frozenset[str]) -> RobotFileParser:
        if host in self.rules:
            return self.rules[host]
        url = f"https://{host}/robots.txt"
        rules = RobotFileParser(url)
        try:
            body, _, _ = fetch(
                self.client,
                url,
                hosts=hosts,
                limit=512_000,
                rate_limits=self.rate_limits,
            )
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            # Public object stores can deny listing the missing robots object.
            # This exception applies only to robots.txt on fixed media CDNs,
            # never to a denied article, API request, or asset.
            if status in {HTTPStatus.NOT_FOUND, HTTPStatus.GONE} or (
                status == HTTPStatus.FORBIDDEN
                and host
                in {
                    "a.storyblok.com",
                    "web-static.cdn.boltgaming.io",
                    "d3tyjtqxpxwenc.cloudfront.net",
                    "ddv.assets.gameloft.com",
                    "d169gnos68toqd.cloudfront.net",
                }
            ):
                rules.allow_all = True
            elif status in {HTTPStatus.FORBIDDEN, HTTPStatus.UNAUTHORIZED}:
                rules.disallow_all = True
            else:
                raise
        else:
            rules.parse(body.decode("utf-8-sig", "replace").splitlines())
        self.rules[host] = rules
        return rules

    def _check(self, url: httpx.URL, hosts: frozenset[str]) -> None:
        rules = self._robots(url.host, hosts)
        if not rules.can_fetch(USER_AGENT, str(url)):
            msg = f"{url.host} excludes this path in robots.txt"
            raise ExcludedError(msg)
        interval = max(self.interval, rules.crawl_delay(USER_AGENT) or 0)
        delay = self.last_request.get(url.host, 0) + interval - monotonic()
        if delay > 0:
            sleep(delay)
        self.last_request[url.host] = monotonic()
        self.client.cookies.clear()

    def get(
        self,
        url: str,
        *,
        media_for: Publisher | None = None,
    ) -> tuple[bytes, str, str]:
        """Get a resolved endpoint or an allowlisted asset, checking each redirect.

        Returns:
            The matching archived records and their public metadata.

        Raises:
            ValueError: The source data is missing, malformed or unsupported.
        """
        if not media_for and httpx.URL(url).host not in ENDPOINT_HOSTS:
            msg = "Unrecognized publisher endpoint"
            raise ValueError(msg)
        hosts = (
            MEDIA_HOSTS[media_for] if media_for else frozenset({httpx.URL(url).host})
        )
        return fetch(
            self.client,
            url,
            hosts=hosts,
            limit=ASSET_LIMIT if media_for else PAGE_LIMIT,
            check=lambda target: self._check(target, hosts),
            rate_limits=self.rate_limits,
        )
