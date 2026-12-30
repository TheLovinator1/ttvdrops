from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlparse

import httpx
from celery import shared_task
from django.core.files.base import ContentFile
from django.core.management import call_command

from twitch.utils import save_file_field

if TYPE_CHECKING:
    from urllib.parse import ParseResult

    from django.db.models.fields.files import ImageFieldFile
    from PIL.Image import Image
    from PIL.ImageFile import ImageFile

logger: logging.Logger = logging.getLogger("ttvdrops.tasks")


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def scan_pending_twitch_files(self) -> None:  # ruff:ignore[unannotated-parameter]
    """Scan TTVDROPS_PENDING_DIR for JSON files and dispatch an import task for each."""
    pending_dir: str = os.getenv("TTVDROPS_PENDING_DIR", "")
    if not pending_dir:
        logger.warning("TTVDROPS_PENDING_DIR is not set; skipping scan.")
        return

    path = Path(pending_dir)
    if not path.is_dir():
        logger.warning("TTVDROPS_PENDING_DIR %r is not a directory.", pending_dir)
        return

    json_files: list[Path] = sorted(f for f in path.rglob("*.json") if f.is_file())
    for json_file in json_files:
        import_twitch_file.delay(str(json_file))

    if json_files:
        logger.info("Dispatched %d Twitch file import task(s).", len(json_files))


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def import_twitch_file(self, file_path: str) -> None:  # ruff:ignore[unannotated-parameter]
    """Import a single Twitch JSON drop file via BetterImportDrops logic."""
    from twitch.management.commands.better_import_drops import Command as Importer  # ruff:ignore[import-outside-top-level]

    path = Path(file_path)
    if not path.is_file():
        # Already moved to imported/ or broken/ by a prior run.
        logger.debug("File %s no longer exists; skipping.", file_path)
        return

    try:
        Importer().handle(
            path=path,
            recursive=False,
            crash_on_error=False,
            skip_broken_moves=False,
            skip_completed_moves=False,
            verbose=False,
        )
    except Exception as exc:
        logger.exception("Failed to import %s.", file_path)
        raise self.retry(exc=exc) from exc


def _download_and_save(url: str, name: str, file_field: ImageFieldFile) -> bool:
    """Download url and save the content to file_field (Django ImageField).

    Files that are already cached (non-empty .name) are skipped.

    Returns:
        True when the image was saved, False when skipped or on error.
    """
    if not url or file_field is None:
        return False

    if getattr(file_field, "name", None):
        return False  # already cached

    parsed: ParseResult = urlparse(url)
    suffix: str = Path(parsed.path).suffix or ".jpg"
    file_name: str = f"{name}{suffix}"

    try:
        with httpx.Client(timeout=20, follow_redirects=True) as client:
            response = client.get(url)
            response.raise_for_status()
    except httpx.HTTPError:
        logger.warning("HTTP error downloading image for %r.", name)
        return False

    save_file_field(file_field, file_name, ContentFile(response.content))

    image_path: str | None = getattr(file_field, "path", None)
    if image_path:
        _convert_to_modern_formats(Path(image_path))

    return True


def _convert_to_modern_formats(source: Path) -> None:
    """Convert *source* image to WebP and AVIF alongside the original."""
    # GIFs are intentionally excluded because this RGB path flattens animation.
    if not source.exists() or source.suffix.lower() not in {".jpg", ".jpeg", ".png"}:
        return

    try:
        img = _open_and_prepare_image(source)
    except Exception:  # ruff:ignore[catch-exception-or-base-exception]
        logger.debug("Format conversion failed for %s.", source)
        return

    _save_modern_formats(img, source)


def _open_and_prepare_image(source: Path) -> Image:
    """Open an image and convert it to an RGB-mode PIL Image.

    Returns:
        An RGB-mode PIL Image ready for saving in modern formats.
    """
    from PIL import Image  # ruff:ignore[import-outside-top-level]

    with Image.open(source) as raw:
        if raw.mode in {"RGBA", "LA"} or (
            raw.mode == "P" and "transparency" in raw.info
        ):
            background: Image = Image.new("RGB", raw.size, (255, 255, 255))
            rgba: Image | ImageFile = raw.convert("RGBA") if raw.mode == "P" else raw
            mask: Image | None = (
                rgba.split()[-1] if rgba.mode in {"RGBA", "LA"} else None
            )
            background.paste(rgba, mask=mask)
            return background
        if raw.mode != "RGB":
            return raw.convert("RGB")
        return raw.copy()


def _save_modern_formats(img: Image, source: Path) -> None:
    """Save *img* as WebP and AVIF alongside the original *source*."""
    for fmt, ext in (("WEBP", ".webp"), ("AVIF", ".avif")):
        out: Path = source.with_suffix(ext)
        try:
            img.save(out, fmt, quality=80)
        except Exception:  # ruff:ignore[catch-exception-or-base-exception]
            logger.debug("Could not convert %s to %s.", source, fmt)


# ---------------------------------------------------------------------------
# Per-model image tasks - triggered by post_save signals on new records
# ---------------------------------------------------------------------------


@shared_task(bind=True, max_retries=3, default_retry_delay=300)
def download_game_image(self, game_pk: int) -> None:  # ruff:ignore[unannotated-parameter]
    """Download and cache the box art image for a single Game."""
    from twitch.models import Game  # ruff:ignore[import-outside-top-level]
    from twitch.utils import is_twitch_box_art_url  # ruff:ignore[import-outside-top-level]
    from twitch.utils import normalize_twitch_box_art_url  # ruff:ignore[import-outside-top-level]

    try:
        game = Game.objects.get(pk=game_pk)
    except Game.DoesNotExist:
        return

    if not game.box_art or not is_twitch_box_art_url(game.box_art):
        return

    url = normalize_twitch_box_art_url(game.box_art)
    try:
        _download_and_save(url, game.twitch_id, game.box_art_file)
    except Exception as exc:
        raise self.retry(exc=exc) from exc


@shared_task(bind=True, max_retries=3, default_retry_delay=300)
def download_campaign_image(self, campaign_pk: int) -> None:  # ruff:ignore[unannotated-parameter]
    """Download and cache the image for a single DropCampaign."""
    from twitch.models import DropCampaign  # ruff:ignore[import-outside-top-level]

    try:
        campaign = DropCampaign.objects.get(pk=campaign_pk)
    except DropCampaign.DoesNotExist:
        return

    if not campaign.image_url:
        return

    try:
        _download_and_save(campaign.image_url, campaign.twitch_id, campaign.image_file)
    except Exception as exc:
        raise self.retry(exc=exc) from exc


@shared_task(bind=True, max_retries=3, default_retry_delay=300)
def download_benefit_image(self, benefit_pk: int) -> None:  # ruff:ignore[unannotated-parameter]
    """Download and cache the image for a single DropBenefit."""
    from twitch.models import DropBenefit  # ruff:ignore[import-outside-top-level]

    try:
        benefit = DropBenefit.objects.get(pk=benefit_pk)
    except DropBenefit.DoesNotExist:
        return

    if not benefit.image_asset_url:
        return

    try:
        _download_and_save(
            url=benefit.image_asset_url,
            name=benefit.twitch_id,
            file_field=benefit.image_file,
        )
    except Exception as exc:
        raise self.retry(exc=exc) from exc


@shared_task(bind=True, max_retries=3, default_retry_delay=300)
def download_reward_campaign_image(self, reward_pk: int) -> None:  # ruff:ignore[unannotated-parameter]
    """Download and cache the image for a single RewardCampaign."""
    from twitch.models import RewardCampaign  # ruff:ignore[import-outside-top-level]

    try:
        reward = RewardCampaign.objects.get(pk=reward_pk)
    except RewardCampaign.DoesNotExist:
        return

    if not reward.image_url:
        return

    try:
        _download_and_save(reward.image_url, reward.twitch_id, reward.image_file)
    except Exception as exc:
        raise self.retry(exc=exc) from exc


@shared_task
def download_all_images() -> None:
    """Weekly full-refresh: download images for all Twitch models."""
    call_command("download_box_art", force=True)
    call_command("download_campaign_images", model="all", force=True)
    call_command("convert_images_to_modern_formats")


# ---------------------------------------------------------------------------
# Twitch API tasks
# ---------------------------------------------------------------------------


@shared_task(bind=True, max_retries=3, default_retry_delay=120)
def import_chat_badges(self) -> None:  # ruff:ignore[unannotated-parameter]
    """Fetch and upsert Twitch global chat badges via the Helix API."""
    try:
        call_command("import_chat_badges")
    except Exception as exc:
        raise self.retry(exc=exc) from exc


# ---------------------------------------------------------------------------
# Maintenance
# ---------------------------------------------------------------------------


@shared_task
def backup_database() -> None:
    """Back up the public dataset tables as compressed SQL and JSON."""
    call_command("backup_db")
