from unittest.mock import patch

from kick.tasks import download_all_kick_images


def test_download_all_kick_images_calls_command() -> None:
    """It should download missing Kick images without forcing existing ones."""
    with patch("kick.tasks.call_command") as call_command_mock:
        download_all_kick_images.run()

    call_command_mock.assert_called_once_with("download_kick_images", force=False)


def test_download_all_kick_images_force_refreshes() -> None:
    """The weekly refresh should re-download existing Kick images."""
    with patch("kick.tasks.call_command") as call_command_mock:
        download_all_kick_images.run(force=True)

    call_command_mock.assert_called_once_with("download_kick_images", force=True)
