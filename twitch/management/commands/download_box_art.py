from concurrent.futures import FIRST_COMPLETED
from concurrent.futures import Future
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import wait
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlparse

import httpx
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import connection
from PIL import Image

from twitch.models import Game
from twitch.utils import is_twitch_box_art_url
from twitch.utils import normalize_twitch_box_art_url
from twitch.utils import save_file_field

if TYPE_CHECKING:
    from urllib.parse import ParseResult

    from django.core.management.base import CommandParser
    from django.db.models import QuerySet


class Command(BaseCommand):
    """Download and cache Twitch game box art locally."""

    help = "Download and cache Twitch game box art locally."

    def add_arguments(self, parser: CommandParser) -> None:
        """Register command arguments."""
        parser.add_argument(
            "--limit",
            type=int,
            default=None,
            help="Limit the number of games to process.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Re-download even if a local box art file already exists.",
        )
        parser.add_argument(
            "--workers",
            type=int,
            default=8,
            help="Number of concurrent downloads (default: 8).",
        )

    def handle(  # ruff:ignore[too-many-locals]
        self,
        *_args: str,
        **options: str | bool | int | None,
    ) -> None:
        """Download Twitch box art images for all games."""
        limit_value: str | bool | int | None = options.get("limit")
        limit: int | None = limit_value if isinstance(limit_value, int) else None
        force: bool = bool(options.get("force"))

        queryset: QuerySet[Game] = Game.objects.all().order_by("twitch_id")
        if limit:
            queryset = queryset[:limit]

        workers_value: str | bool | int | None = options.get("workers")
        workers: int = (
            workers_value if isinstance(workers_value, int) and workers_value > 0 else 8
        )

        total: int = queryset.count()
        downloaded: int = 0
        skipped: int = 0
        failed: int = 0
        placeholders_404: int = 0

        limits = httpx.Limits(
            max_connections=workers,
            max_keepalive_connections=workers,
        )
        with (
            httpx.Client(timeout=20, follow_redirects=True, limits=limits) as client,
            ThreadPoolExecutor(max_workers=workers) as executor,
        ):
            pending: set[Future[tuple[str, str]]] = set()
            games = iter(queryset.iterator(chunk_size=1000))
            exhausted: bool = False

            while True:
                while not exhausted and len(pending) < workers * 2:
                    try:
                        game = next(games)
                    except StopIteration:
                        exhausted = True
                        break
                    pending.add(
                        executor.submit(
                            self._download_game_worker,
                            game,
                            client=client,
                            force=force,
                        ),
                    )

                if not pending:
                    break

                done, pending = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    status, message = future.result()
                    if status == "downloaded":
                        downloaded += 1
                    elif status == "placeholder":
                        placeholders_404 += 1
                        skipped += 1
                    elif status == "skipped":
                        skipped += 1
                    else:
                        failed += 1

                    if message:
                        self.stdout.write(self.style.WARNING(message))

        self.stdout.write(
            self.style.SUCCESS(
                f"Processed {total} games. Downloaded: {downloaded}, skipped: {skipped}, "
                f"404 placeholders: {placeholders_404}, failed: {failed}.",
            ),
        )
        box_art_dir: Path = Path(settings.MEDIA_ROOT) / "games" / "box_art"
        self.stdout.write(self.style.SUCCESS(f"Saved box art to: {box_art_dir}"))

        # Convert downloaded images to modern formats (WebP, AVIF)
        if downloaded > 0:
            self.stdout.write(
                self.style.MIGRATE_HEADING(
                    "\nConverting downloaded images to modern formats...",
                ),
            )
            call_command("convert_images_to_modern_formats")

    def _download_game_worker(
        self,
        game: Game,
        *,
        client: httpx.Client,
        force: bool,
    ) -> tuple[str, str]:
        """Run one download task and close the worker thread's DB connection.

        Returns:
            The status and optional message from ``_download_game``.
        """
        try:
            return self._download_game(game, client=client, force=force)
        finally:
            connection.close()

    def _download_game(
        self,
        game: Game,
        *,
        client: httpx.Client,
        force: bool,
    ) -> tuple[str, str]:
        """Download and save one game's box art.

        Args:
            game: Game whose box art should be downloaded.
            client: Shared HTTP client for the worker pool.
            force: Re-download even when a local file already exists.

        Returns:
            A status string and an optional message for the caller to print.
        """
        if not game.box_art or not is_twitch_box_art_url(game.box_art):
            return "skipped", ""

        if game.box_art_file and getattr(game.box_art_file, "name", "") and not force:
            return "skipped", ""

        normalized_url: str = normalize_twitch_box_art_url(game.box_art)
        parsed_url: ParseResult = urlparse(normalized_url)
        suffix: str = Path(parsed_url.path).suffix or ".jpg"
        file_name: str = f"{game.twitch_id}{suffix}"

        try:
            response: httpx.Response = client.get(normalized_url)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            return (
                "failed",
                f"Failed to download box art for {game.twitch_id}: {exc}",
            )

        if response.url.path.endswith("/ttv-static/404_boxart.jpg"):
            return "placeholder", ""

        if game.box_art_file is None:
            return "failed", f"No box art file field for {game.twitch_id}"

        try:
            save_file_field(
                game.box_art_file,
                file_name,
                ContentFile(response.content),
            )
        except (OSError, ValueError) as exc:
            return (
                "failed",
                f"Failed to save box art for {game.twitch_id}: {exc}",
            )

        # Auto-convert to WebP and AVIF
        box_art_path: str | None = getattr(game.box_art_file, "path", None)
        conversion_warning: str = ""
        if box_art_path:
            conversion_warning = self._convert_to_modern_formats(box_art_path) or ""

        return "downloaded", conversion_warning

    def _convert_to_modern_formats(self, image_path: str) -> str | None:
        """Convert downloaded image to WebP and AVIF formats.

        Args:
            image_path: Absolute path to the downloaded image file

        Returns:
            A warning message when conversion fails, otherwise None.
        """
        try:
            self._perform_image_conversion(image_path)
        except (OSError, ValueError) as e:
            # Don't fail the download if conversion fails
            return f"Failed to convert {image_path}: {e}"
        return None

    def _perform_image_conversion(self, image_path: str) -> None:
        """Perform the actual image conversion to WebP and AVIF."""
        source_path = Path(image_path)
        # GIFs are intentionally excluded because this RGB path flattens animation.
        if not source_path.exists() or source_path.suffix.lower() not in {
            ".jpg",
            ".jpeg",
            ".png",
        }:
            return

        base_path = source_path.with_suffix("")
        webp_path = base_path.with_suffix(".webp")
        avif_path = base_path.with_suffix(".avif")

        with Image.open(source_path) as img:
            # Convert to RGB if needed
            if img.mode in {"RGBA", "LA"} or (
                img.mode == "P" and "transparency" in img.info
            ):
                background = Image.new("RGB", img.size, (255, 255, 255))
                rgba_img = img.convert("RGBA") if img.mode == "P" else img
                background.paste(
                    rgba_img,
                    mask=rgba_img.split()[-1]
                    if rgba_img.mode in {"RGBA", "LA"}
                    else None,
                )
                rgb_img = background
            elif img.mode != "RGB":
                rgb_img = img.convert("RGB")
            else:
                rgb_img = img

            # Save WebP
            rgb_img.save(webp_path, "WEBP", quality=85, method=6)

            # Save AVIF
            rgb_img.save(avif_path, "AVIF", quality=85, speed=4)
