from typing import TYPE_CHECKING

from django.conf import settings
from django.http import HttpResponse
from django.test import RequestFactory

from core.middleware import LinkHeadersMiddleware

if TYPE_CHECKING:
    from django.http import HttpRequest


def _run_middleware(path: str) -> HttpResponse:
    """Run the Link headers middleware for a request to ``path``.

    Returns:
        HttpResponse: The response produced by the middleware.
    """
    request: HttpRequest = RequestFactory().get(path)
    middleware = LinkHeadersMiddleware(lambda _request: HttpResponse("ok"))
    return middleware(request)


def test_homepage_has_discovery_link_headers() -> None:
    """The homepage advertises the API catalog, spec, docs, and MCP card."""
    response = _run_middleware("/")

    link: str = response.headers["Link"]
    assert '</.well-known/api-catalog>; rel="api-catalog"' in link
    assert '</api/v1/openapi.json>; rel="service-desc"' in link
    assert '</api/v1/docs/>; rel="service-doc"' in link
    assert '</.well-known/mcp/server-card.json>; rel="describedby"' in link
    assert '</llms.txt>; rel="describedby"; type="text/plain"' in link
    assert link == LinkHeadersMiddleware.homepage_link_header


def test_non_homepage_does_not_get_homepage_link_headers() -> None:
    """Other paths do not inherit the homepage discovery headers."""
    response = _run_middleware("/about/")

    assert "Link" not in response.headers


def test_link_headers_middleware_is_registered() -> None:
    """The middleware is active in the Django middleware stack."""
    assert "core.middleware.LinkHeadersMiddleware" in settings.MIDDLEWARE
