"""Tests for optional IndexNow submission configuration."""

from __future__ import annotations

from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings
from index_now import IndexNowAuthentication

from core.tasks import submit_indexnow_task


@override_settings(INDEXNOW_API_KEY_LOCATION="")
def test_submit_indexnow_task_skips_when_not_configured() -> None:
    """The automatic task should do nothing until a key location is configured."""
    with patch("core.tasks.call_command") as call_command_mock:
        submit_indexnow_task.run()

    call_command_mock.assert_not_called()


@override_settings(
    INDEXNOW_API_KEY_LOCATION="https://ttvdrops.org/abc12345.txt",
)
def test_submit_indexnow_task_passes_configured_key_location() -> None:
    """The task should forward the configured key file URL to the command."""
    with patch("core.tasks.call_command") as call_command_mock:
        submit_indexnow_task.run()

    call_command_mock.assert_called_once_with(
        "submit_indexnow",
        api_key_location="https://ttvdrops.org/abc12345.txt",
    )


@override_settings(
    INDEXNOW_API_KEY_LOCATION="https://ttvdrops.org/abc12345.txt",
)
def test_submit_indexnow_task_retries_on_command_error() -> None:
    """Transient command failures should be retried by Celery."""
    error = RuntimeError("boom")

    with (
        patch("core.tasks.call_command", side_effect=error),
        patch.object(
            submit_indexnow_task,
            "retry",
            side_effect=RuntimeError("retried"),
        ) as retry_mock,
        pytest.raises(RuntimeError, match="retried"),
    ):
        submit_indexnow_task.run()

    retry_mock.assert_called_once_with(exc=error)


@override_settings(INDEXNOW_API_KEY_LOCATION="")
def test_submit_indexnow_command_requires_key_location() -> None:
    """Running the command without a key location should fail clearly."""
    with pytest.raises(
        CommandError,
        match="IndexNow API key location is not configured",
    ):
        call_command("submit_indexnow", stdout=StringIO())


@override_settings(
    BASE_URL="https://ttvdrops.org",
    INDEXNOW_API_KEY_LOCATION="https://ttvdrops.org/abc12345.txt",
)
def test_submit_indexnow_command_uses_settings_urls() -> None:
    """The command should use BASE_URL and the configured key file URL."""
    with (
        patch(
            "core.management.commands.submit_indexnow.get_urls_from_sitemap",
            return_value=["https://ttvdrops.org/"],
        ) as get_urls_mock,
        patch(
            "core.management.commands.submit_indexnow.submit_urls_to_index_now",
            return_value=200,
        ) as submit_mock,
    ):
        call_command("submit_indexnow", stdout=StringIO())

    get_urls_mock.assert_called_once_with(
        sitemap_url="https://ttvdrops.org/sitemap.xml",
        list_of_urls=[],
    )
    submit_mock.assert_called_once_with(
        authentication=IndexNowAuthentication(
            host="ttvdrops.org",
            api_key="abc12345",
            api_key_location="https://ttvdrops.org/abc12345.txt",
        ),
        urls=["https://ttvdrops.org/"],
    )


@override_settings(
    BASE_URL="https://ttvdrops.org",
    INDEXNOW_API_KEY_LOCATION="https://ttvdrops.lovinator.space/abc12345.txt",
)
def test_submit_indexnow_command_rejects_legacy_key_host() -> None:
    """The key file must be hosted on the same domain as the submitted sitemap."""
    with pytest.raises(CommandError, match="same host as BASE_URL"):
        call_command("submit_indexnow", stdout=StringIO())


@override_settings(
    BASE_URL="https://ttvdrops.org",
    INDEXNOW_API_KEY_LOCATION="https://ttvdrops.org/abc12345.txt",
)
def test_submit_indexnow_excludes_archive_previews() -> None:
    """An old sitemap cannot cause unfinished archive URLs to be submitted."""
    urls = [
        "https://ttvdrops.org/",
        "https://ttvdrops.org/publishers/",
        "https://ttvdrops.org/publishers/85/?tab=files",
        "https://ttvdrops.org/api/v1/publishers/snapshots/",
        "https://ttvdrops.org/media/publishers/media/art.png",
        "https://ttvdrops.org/overwatch/",
        "https://ttvdrops.org/overwatch/1/",
        "https://ttvdrops.org/api/v1/overwatch/snapshots/",
        "https://ttvdrops.org/media/overwatch/media/art.png",
        "https://ttvdrops.org/facepunch/",
    ]
    with (
        patch(
            "core.management.commands.submit_indexnow.get_urls_from_sitemap",
            return_value=urls,
        ),
        patch(
            "core.management.commands.submit_indexnow.submit_urls_to_index_now",
            return_value=200,
        ) as submit_mock,
    ):
        call_command("submit_indexnow", stdout=StringIO())
    assert submit_mock.call_args.kwargs["urls"] == [urls[0], urls[-1]]
