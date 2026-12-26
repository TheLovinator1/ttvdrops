import json
from typing import TYPE_CHECKING

from django.test import SimpleTestCase
from django.urls import reverse

from core.cache import is_excluded

if TYPE_CHECKING:
    from django.test.client import _MonkeyPatchedWSGIResponse


class ApiCatalogTest(SimpleTestCase):
    """Tests for the RFC 9727 API catalog endpoint."""

    def test_api_catalog_is_served_as_linkset_json(self) -> None:
        """The catalog is discoverable with the required media type."""
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("core:api_catalog"),
        )

        assert response.status_code == 200
        assert response["Content-Type"] == "application/linkset+json"
        catalog: dict[str, list[dict[str, object]]] = json.loads(response.content)
        linkset = catalog["linkset"]
        assert len(linkset) == 2
        entry = linkset[0]
        assert entry["anchor"] == "https://ttvdrops.lovinator.space/api/v1/"
        assert entry["service-desc"] == [
            {
                "href": "https://ttvdrops.lovinator.space/api/v1/openapi.json",
                "type": "application/json",
            },
        ]
        assert entry["service-doc"] == [
            {
                "href": "https://ttvdrops.lovinator.space/api/v1/docs/",
                "type": "text/html",
            },
        ]
        mcp_entry = linkset[1]
        assert mcp_entry["anchor"] == "https://ttvdrops.lovinator.space/mcp"
        assert mcp_entry["service-desc"] == [
            {
                "href": (
                    "https://ttvdrops.lovinator.space/.well-known/mcp/server-card.json"
                ),
                "type": "application/json",
            },
        ]
        assert mcp_entry["service-doc"] == [
            {
                "href": "https://ttvdrops.lovinator.space/docs/mcp/",
                "type": "text/html",
            },
        ]

    def test_pages_advertise_the_api_catalog(self) -> None:
        """Pages link to the API catalog so crawlers can discover it."""
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("core:about"),
        )

        assert response.status_code == 200
        assert (
            '<link rel="api-catalog" href="/.well-known/api-catalog" />'
            in response.content.decode()
        )

    def test_api_catalog_is_not_full_page_cached(self) -> None:
        """The catalog bypasses the HTML page cache like other well-known files."""
        assert is_excluded("/.well-known/api-catalog")
