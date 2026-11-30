from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from django.core.management import call_command
from django.test import SimpleTestCase
from django.test import override_settings
from PIL import Image


class ConvertImagesCommandTests(SimpleTestCase):
    """Tests for the image conversion management command."""

    def test_creates_box_art_thumbnail_at_requested_size(self) -> None:
        """Box art should get a small WebP/AVIF dashboard thumbnail."""
        with TemporaryDirectory() as temporary_directory:
            media_root = Path(temporary_directory)
            box_art_dir = media_root / "games" / "box_art"
            box_art_dir.mkdir(parents=True)
            source_path = box_art_dir / "game.jpg"
            Image.new("RGB", (600, 800), (255, 0, 0)).save(source_path)

            with override_settings(MEDIA_ROOT=media_root):
                call_command("convert_images_to_modern_formats", verbosity=0)

            for extension in (".webp", ".avif"):
                thumbnail_path = box_art_dir / f"game_64x85{extension}"
                assert thumbnail_path.exists()
                with Image.open(thumbnail_path) as thumbnail:
                    assert thumbnail.size == (64, 85)

    def test_skips_unreadable_files_without_traceback(self) -> None:
        """Junk files with image extensions should be reported, not crash."""
        with TemporaryDirectory() as temporary_directory:
            media_root = Path(temporary_directory)
            box_art_dir = media_root / "games" / "box_art"
            box_art_dir.mkdir(parents=True)
            (box_art_dir / "broken.png").write_bytes(b"not an image")
            output = StringIO()

            with override_settings(MEDIA_ROOT=media_root):
                call_command(
                    "convert_images_to_modern_formats",
                    stdout=output,
                    verbosity=0,
                )

            assert "Skipped (unreadable files): 1" in output.getvalue()
            assert "Traceback" not in output.getvalue()
            assert not (box_art_dir / "broken_64x85.webp").exists()

    def test_does_not_create_thumbnail_for_other_images(self) -> None:
        """Only box art needs the dashboard-sized thumbnail."""
        with TemporaryDirectory() as temporary_directory:
            media_root = Path(temporary_directory)
            image_dir = media_root / "benefits" / "images"
            image_dir.mkdir(parents=True)
            source_path = image_dir / "benefit.png"
            Image.new("RGB", (300, 300), (0, 255, 0)).save(source_path)

            with override_settings(MEDIA_ROOT=media_root):
                call_command("convert_images_to_modern_formats", verbosity=0)

            assert not (image_dir / "benefit_64x85.webp").exists()
            assert not (image_dir / "benefit_64x85.avif").exists()
