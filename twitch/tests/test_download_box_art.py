"""Tests for the concurrent box art download command."""

from __future__ import annotations

import io
from typing import TYPE_CHECKING
from unittest.mock import MagicMock
from urllib.parse import urlparse

import pytest
from PIL import Image

from twitch.management.commands.download_box_art import Command
from twitch.models import Game

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_django.fixtures import Settings


def _png_bytes() -> bytes:
    """Return a tiny valid PNG image."""
    buffer = io.BytesIO()
    Image.new("RGB", (8, 10), "red").save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.mark.django_db
@pytest.mark.no_zeal
def test_download_game_saves_image_and_modern_formats(
    settings: Settings,
    tmp_path: Path,
) -> None:
    """One worker task should download, save and convert the box art."""
    settings.MEDIA_ROOT = tmp_path
    game: Game = Game.objects.create(
        twitch_id="box-art-worker-game",
        display_name="Box Art Worker Game",
        box_art="https://static-cdn.jtvnw.net/ttv-boxart/123_IGDB-600x800.png",
    )

    image_bytes: bytes = _png_bytes()
    response = MagicMock()
    response.content = image_bytes
    response.url = urlparse(
        "https://static-cdn.jtvnw.net/ttv-boxart/123_IGDB.png",
    )
    response.raise_for_status.return_value = None
    client = MagicMock()
    client.get.return_value = response

    status, message = Command()._download_game(
        game,
        client=client,
        force=False,
    )

    assert status == "downloaded"
    assert not message
    client.get.assert_called_once_with(
        "https://static-cdn.jtvnw.net/ttv-boxart/123_IGDB.png",
    )

    game.refresh_from_db()
    assert game.box_art_file.name
    assert (tmp_path / game.box_art_file.name).read_bytes() == image_bytes
    assert (tmp_path / game.box_art_file.name).with_suffix(".webp").exists()
    assert (tmp_path / game.box_art_file.name).with_suffix(".avif").exists()


@pytest.mark.django_db
@pytest.mark.no_zeal
def test_download_game_skips_cached_file_without_force(
    settings: Settings,
    tmp_path: Path,
) -> None:
    """Cached box art should not be downloaded again unless forced."""
    settings.MEDIA_ROOT = tmp_path
    cached_path = tmp_path / "games" / "box_art" / "cached.png"
    cached_path.parent.mkdir(parents=True)
    cached_path.write_bytes(_png_bytes())

    game: Game = Game.objects.create(
        twitch_id="cached-box-art-game",
        display_name="Cached Box Art Game",
        box_art="https://static-cdn.jtvnw.net/ttv-boxart/456_IGDB.png",
    )
    game.box_art_file.name = "games/box_art/cached.png"
    game.save(update_fields=["box_art_file"])
    client = MagicMock()

    status, message = Command()._download_game(
        game,
        client=client,
        force=False,
    )

    assert status == "skipped"
    assert not message
    client.get.assert_not_called()
