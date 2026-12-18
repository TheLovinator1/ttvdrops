import json
from typing import TYPE_CHECKING

from django.test import TestCase
from django.urls import reverse

if TYPE_CHECKING:
    from django.test.client import _MonkeyPatchedWSGIResponse


class WebAppManifestTest(TestCase):
    """Tests for the web app manifest that makes the site installable."""

    def test_manifest_is_served_as_json(self) -> None:
        """The manifest must use a JSON MIME type for browsers to accept it."""
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("core:web_app_manifest"),
        )

        assert response.status_code == 200
        assert response["Content-Type"] == "application/manifest+json"
        assert response["Cache-Control"] == "no-cache"
        manifest: dict[str, object] = json.loads(response.content)
        assert manifest["id"] == "/"
        assert manifest["start_url"] == "/"
        assert manifest["scope"] == "/"
        assert manifest["display"] == "standalone"
        icons: list[dict[str, object]] = manifest["icons"]
        assert icons
        # The manifest is served from /site.webmanifest, so relative icon paths
        # would resolve to /<name>.png instead of /static/<name>.png.
        assert all(str(icon["src"]).startswith("/static/") for icon in icons)


class ServiceWorkerTest(TestCase):
    """Tests for the service worker endpoint."""

    def test_service_worker_is_served_from_the_site_root(self) -> None:
        """The service worker needs root scope to control every page."""
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("core:service_worker"),
        )

        assert response.status_code == 200
        assert response["Content-Type"].startswith("text/javascript")
        assert response["Service-Worker-Allowed"] == "/"
        assert response["Cache-Control"] == "no-cache"
        assert "ttvdrops-${RELEASE}" in response.content.decode()

    def test_offline_page_is_available(self) -> None:
        """The service worker precaches the offline fallback page."""
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("core:offline"),
        )

        assert response.status_code == 200
        assert "You are offline" in response.content.decode()


class PwaMarkupTest(TestCase):
    """Tests that pages expose the PWA manifest and install controls."""

    def test_base_page_links_the_manifest_and_install_button(self) -> None:
        """Every page links the manifest and includes the install button."""
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("core:about"),
        )
        content: str = response.content.decode()

        assert '<link rel="manifest" href="/site.webmanifest" />' in content
        assert "data-install-app" in content
        assert 'navigator.serviceWorker.register("/sw.js"' in content
