from typing import TYPE_CHECKING

from django.conf import settings
from django.http.request import HttpRequest
from django.http.response import HttpResponse
from django.utils.cache import get_conditional_response
from django.utils.cache import patch_vary_headers
from django.utils.http import parse_http_date_safe

from core.cache import build_page_key
from core.cache import load_page
from core.cache import log_cache_error
from core.cache import read_versions
from core.cache import render_cached_page
from core.cache import request_bypasses_cache
from core.cache import resolve_route
from core.cache import route_version_names
from core.cache import store_page

if TYPE_CHECKING:
    from collections.abc import Callable
    from re import Match

    from django.http import HttpRequest
    from django.http import HttpResponse

    from core.cache import RouteSpec


class LinkHeadersMiddleware:
    """Advertise machine-readable resources via RFC 8288 Link headers."""

    homepage_link_header: str = '</.well-known/api-catalog>; rel="api-catalog", </api/v1/openapi.json>; rel="service-desc"; type="application/json", </api/v1/docs/>; rel="service-doc"; type="text/html", </.well-known/mcp/server-card.json>; rel="describedby"; type="application/json", </llms.txt>; rel="describedby"; type="text/plain"'

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        """Store the get_response callable."""
        self.get_response: Callable[[HttpRequest], HttpResponse] = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        """Attach discovery Link headers to the homepage response.

        Returns:
            HttpResponse: The response with Link headers where applicable.
        """
        response: HttpResponse = self.get_response(request)
        if request.path == "/" and "Link" not in response.headers:
            response.headers["Link"] = self.homepage_link_header
        return response


class PageCacheMiddleware:
    """Serve cacheable GET responses from the full-page cache.

    Pages are rendered and cached in UTC so every timezone shares one entry.
    The browser converts ``<time datetime="...">`` elements to local time.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        """Store the get_response callable."""
        self.get_response: Callable[[HttpRequest], HttpResponse] = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        """Serve a cached response or render and store a fresh one.

        Returns:
            HttpResponse: The cached or freshly rendered response.
        """
        if not settings.PAGE_CACHE_ENABLED or request.method != "GET":
            return self.get_response(request)

        route = resolve_route(request.path)
        if route is None:
            return self.get_response(request)

        spec, match = route
        if request_bypasses_cache(request):
            return self._mark_bypass(self.get_response(request))

        key: str | None = None
        cached_response: HttpResponse | None = None
        try:
            key, cached_response = self._read_cache(request, spec, match)
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception]
            log_cache_error("middleware", exc)
            key = None

        if cached_response is not None:
            last_modified_header: str | None = cached_response.headers.get(
                "Last-Modified",
            )
            last_modified: int | None = (
                parse_http_date_safe(last_modified_header)
                if last_modified_header
                else None
            )
            conditional: HttpResponse = get_conditional_response(
                request,
                etag=cached_response.headers.get("ETag"),
                last_modified=last_modified,
                response=cached_response,
            )
            return conditional

        response = self.get_response(request)
        if key is None:
            return self._mark_bypass(response)

        stored: bool = False
        try:
            stored = store_page(key, response, spec.ttl)
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception]
            log_cache_error("store", exc)

        if not stored:
            return self._mark_bypass(response)

        if not response.streaming:
            response.headers["X-Cache"] = "MISS"
            if "Cache-Control" not in response.headers:
                response.headers["Cache-Control"] = f"public, max-age={spec.ttl}"
            patch_vary_headers(response, ("Accept-Encoding", "Cookie"))
        return response

    @staticmethod
    def _read_cache(
        request: HttpRequest,
        spec: RouteSpec,
        match: Match[str],
    ) -> tuple[str | None, HttpResponse | None]:
        """Look up a cached response for a request.

        Args:
            request: The incoming request.
            spec: Route policy for the matched page.
            match: Regex match for the route.

        Returns:
            The cache key (if one could be built) and the cached response, if any.
        """
        versions = read_versions(route_version_names(spec, match))
        key = build_page_key(spec, match, request, versions)
        if key is None:
            return None, None
        entry = load_page(key)
        if entry is None:
            return key, None
        return key, render_cached_page(entry, spec, request)

    @staticmethod
    def _mark_bypass(response: HttpResponse) -> HttpResponse:
        """Mark an uncached response for operational visibility.

        Args:
            response: The response from the view.

        Returns:
            The same response, marked as a cache bypass when possible.
        """
        if not response.streaming:
            response.headers["X-Cache"] = "BYPASS"
        return response
