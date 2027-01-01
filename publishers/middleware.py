"""Keep the unfinished archive out of search results while direct previews work."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.http import HttpRequest
    from django.http import HttpResponse


class ArchivePreviewMiddleware:
    """Apply noindex even when the response comes from the full-page cache."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        """Store the next response handler."""
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        """Return the preview response with search indexing disabled."""
        response = self.get_response(request)
        if request.path.startswith((
            "/overwatch/",
            "/api/v1/overwatch/",
            "/media/overwatch/",
            "/publishers/",
            "/api/v1/publishers/",
            "/media/publishers/",
        )):
            response["X-Robots-Tag"] = "noindex, nofollow"
        return response
