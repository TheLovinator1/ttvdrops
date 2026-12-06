import json
import os
import sys
from datetime import UTC
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any
from typing import Literal
from urllib.parse import urlparse

import httpx
import json_repair
import pghistory
from colorama import Fore
from colorama import Style
from colorama import init as colorama_init
from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand
from django.core.management.base import CommandError
from django.utils import timezone
from pydantic import ValidationError
from tqdm import tqdm

from twitch.history_timestamps import backdate_context_events
from twitch.history_timestamps import parse_filename_timestamp
from twitch.models import Channel
from twitch.models import DropBenefit
from twitch.models import DropBenefitEdge
from twitch.models import DropCampaign
from twitch.models import Game
from twitch.models import Organization
from twitch.models import Reward
from twitch.models import RewardCampaign
from twitch.models import TimeBasedDrop
from twitch.schemas import GraphQLResponse
from twitch.schemas import OrganizationSchema
from twitch.utils import image_tasks_suppressed
from twitch.utils import is_twitch_box_art_url
from twitch.utils import merge_channel_names
from twitch.utils import normalize_twitch_image_url
from twitch.utils import parse_date
from twitch.utils import prefer_earliest_benefit_snapshot
from twitch.utils import save_file_field

if TYPE_CHECKING:
    from collections.abc import Mapping

    from django.core.management.base import CommandParser
    from django.db.models import Model
    from json_repair import JSONReturnType

    from core.types import ModelFieldValue
    from twitch.schemas import ChannelInfoSchema
    from twitch.schemas import CurrentUserSchema
    from twitch.schemas import DropBenefitEdgeSchema
    from twitch.schemas import DropBenefitSchema
    from twitch.schemas import DropCampaignACLSchema
    from twitch.schemas import DropCampaignSchema
    from twitch.schemas import GameSchema
    from twitch.schemas import Reward as RewardSchema
    from twitch.schemas import RewardCampaign as RewardCampaignSchema
    from twitch.schemas import TimeBasedDropSchema


def get_broken_directory_root() -> Path:
    """Get the root broken directory path from environment or default.

    Reads from TTVDROPS_BROKEN_DIR environment variable if set,
    otherwise defaults to a directory in the current user's home.

    Returns:
        Path to the root broken directory.
    """
    env_path: str | None = os.environ.get("TTVDROPS_BROKEN_DIR")
    if env_path:
        return Path(env_path)

    # Default to ~/ttvdrops/broken/
    home: Path = Path.home()
    return home / "ttvdrops" / "broken"


def get_imported_directory_root() -> Path:
    """Get the root imported directory path from environment or default.

    Reads from TTVDROPS_IMPORTED_DIR environment variable if set,
    otherwise defaults to a directory in the current user's home.

    Returns:
        Path to the root imported directory.
    """
    env_path: str | None = os.environ.get("TTVDROPS_IMPORTED_DIR")
    if env_path:
        return Path(env_path)

    # Default to ~/ttvdrops/imported/
    home: Path = Path.home()
    return home / "ttvdrops" / "imported"


def _build_broken_directory(reason: str, operation_name: str | None = None) -> Path:
    """Compute a deeply nested broken directory for triage.

    Directory pattern: <broken_root>/<reason>/<operation>/<YYYY>/<MM>/<DD>
    This keeps unrelated failures isolated and easy to browse later.

    Args:
        reason: High-level reason bucket (e.g., validation_failed).
        operation_name: Optional operationName extracted from the payload.

    Returns:
        Path to the directory where the file should live.
    """
    safe_reason: str = reason.replace(" ", "_")
    now: datetime = datetime.now(tz=UTC)

    # If operation_name matches reason, skip it to avoid duplicate directories
    if operation_name and operation_name.replace(" ", "_") == safe_reason:
        broken_dir: Path = (
            get_broken_directory_root()
            / safe_reason
            / f"{now:%Y}"
            / f"{now:%m}"
            / f"{now:%d}"
        )
    else:
        op_segment: str = (operation_name or "unknown_op").replace(" ", "_")
        broken_dir = (
            get_broken_directory_root()
            / safe_reason
            / op_segment
            / f"{now:%Y}"
            / f"{now:%m}"
            / f"{now:%d}"
        )

    broken_dir.mkdir(parents=True, exist_ok=True)
    return broken_dir


def move_failed_validation_file(
    file_path: Path,
    operation_name: str | None = None,
) -> Path:
    """Moves a file that failed validation to a 'broken' subdirectory.

    Args:
        file_path: Path to the file that failed validation
        operation_name: Optional GraphQL operation name for finer grouping

    Returns:
        Path to the 'broken' directory where the file was moved
    """
    broken_dir: Path = _build_broken_directory(
        reason="validation_failed",
        operation_name=operation_name,
    )

    target_file: Path = broken_dir / file_path.name
    file_path.rename(target_file)

    return broken_dir


def move_file_to_broken_subdir(
    file_path: Path,
    subdir: str,
    operation_name: str | None = None,
) -> Path:
    """Move file to broken/<subdir> and return that directory path.

    Args:
        file_path: The file to move.
        subdir: Subdirectory name under "broken" (e.g., the matched keyword).
        operation_name: Optional GraphQL operation name for finer grouping

    Returns:
        Path to the directory where the file was moved.
    """
    broken_dir: Path = _build_broken_directory(
        reason=subdir,
        operation_name=operation_name,
    )

    target_file: Path = broken_dir / file_path.name
    file_path.rename(target_file)

    return broken_dir


def move_completed_file(
    file_path: Path,
    operation_name: str | None = None,
    campaign_structure: str | None = None,
) -> Path:
    """Move a successfully processed file into an operation-named directory.

    Moves to <imported_root>/<operation_name>/ or
    <imported_root>/<operation_name>/<campaign_structure>/ if campaign_structure is provided.

    Args:
        file_path: Path to the processed JSON file.
        operation_name: GraphQL operationName extracted from the payload.
        campaign_structure: Optional campaign structure type (e.g., "user_drop_campaign").

    Returns:
        Path to the directory where the file was moved.
    """
    safe_op: str = (
        (operation_name or "unknown_op")
        .replace(" ", "_")
        .replace("/", "_")
        .replace("\\", "_")
    )
    target_dir: Path = get_imported_directory_root() / safe_op

    if campaign_structure:
        target_dir /= campaign_structure

    target_dir.mkdir(parents=True, exist_ok=True)

    target_file: Path = target_dir / file_path.name
    file_path.rename(target_file)

    return target_dir


# Pre-compute keyword search patterns for faster detection
_KNOWN_NON_CAMPAIGN_PATTERNS: dict[str, str] = {
    keyword: f'"operationName": "{keyword}"'
    for keyword in [
        "ChannelPointsContext",
        "ClaimCommunityPoints",
        "DirectoryPage_Game",
        "DropCurrentSessionContext",
        "DropsPage_ClaimDropRewards",
        "OnsiteNotifications_DeleteNotification",
        "PlaybackAccessToken",
        "streamPlaybackAccessToken",
        "VideoPlayerStreamInfoOverlayChannel",
    ]
}


def detect_non_campaign_keyword(raw_text: str) -> str | None:
    """Detect if payload is a known non-drop-campaign response.

    Looks for operationName values that are commonly present in unrelated
    Twitch API responses. Returns the matched keyword if found.

    Args:
        raw_text: The raw JSON text to scan.

    Returns:
        The matched keyword, or None if no match found.
    """
    for keyword, pattern in _KNOWN_NON_CAMPAIGN_PATTERNS.items():
        if pattern in raw_text:
            return keyword
    return None


def detect_error_only_response(
    parsed_json: JSONReturnType | tuple[JSONReturnType, list[dict[str, str]]] | str,
) -> str | None:
    """Detect if response contains only GraphQL errors and no data.

    Args:
        parsed_json: The parsed JSON data from the file.

    Returns:
        Error description if only errors present, None if data exists.
    """
    # Handle tuple from json_repair
    if isinstance(parsed_json, tuple):
        parsed_json = parsed_json[0]

    # Check if it's a list of responses
    if isinstance(parsed_json, list):
        for item in parsed_json:
            if isinstance(item, dict) and "errors" in item:
                errors: Any = item.get("errors")
                data: Any = item.get("data")
                # Data is missing if key doesn't exist or value is None
                if (
                    errors
                    and data is None
                    and isinstance(errors, list)
                    and len(errors) > 0
                ):
                    first_error: dict[str, Any] = errors[0]
                    message: str = first_error.get("message", "unknown error")
                    return f"error_only: {message}"
        return None

    if not isinstance(parsed_json, dict):
        return None

    # Check if it's a single response dict
    if "errors" in parsed_json:
        errors = parsed_json.get("errors")
        data = parsed_json.get("data")

        # Data is missing if key doesn't exist or value is None
        if errors and data is None and isinstance(errors, list) and len(errors) > 0:
            first_error = errors[0]
            message = first_error.get("message", "unknown error")
            return f"error_only: {message}"

    return None


def extract_operation_name_from_parsed(
    payload: JSONReturnType | tuple[JSONReturnType, list[dict[str, str]]] | str,
) -> str | None:
    """Extract GraphQL operationName from an already parsed JSON payload.

    This is safer than substring scanning. The expected location is
    `payload["extensions"]["operationName"]`, but we guard against missing
    keys.

    Args:
        payload: Parsed JSON object or list.

    Returns:
        The operation name if found, otherwise None.
    """
    # Be defensive; never let provenance extraction break the import.
    # If payload is a list, try to extract from the first item
    if isinstance(payload, list):
        if len(payload) > 0 and isinstance(payload[0], dict):
            return extract_operation_name_from_parsed(payload[0])
        return None

    # json_repair can return (data, repair_log)
    if isinstance(payload, tuple):
        if len(payload) > 0:
            return extract_operation_name_from_parsed(payload[0])
        return None

    if not isinstance(payload, dict):
        return None

    extensions: dict[str, Any] | None = payload.get("extensions")
    if isinstance(extensions, dict):
        op_name: str | None = extensions.get("operationName")
        if isinstance(op_name, str):
            return op_name
    return None


def _validate_repair_result(
    fixed: str,
    parsed_data: dict | list | str,
) -> str | None:
    """Validate that a repaired JSON result contains valid GraphQL responses.

    Args:
        fixed: The repaired JSON string.
        parsed_data: The parsed JSON data.

    Returns:
        The string to return if valid, or None to continue trying other strategies.
    """
    # If it's a list, validate all items are GraphQL responses
    if isinstance(parsed_data, list):
        # Filter to only keep GraphQL responses
        filtered = [
            item
            for item in parsed_data
            if isinstance(item, dict) and ("data" in item or "extensions" in item)
        ]
        if filtered:
            # If we filtered anything out, return the filtered version
            if len(filtered) < len(parsed_data):
                return json.dumps(filtered)
            # Otherwise return as-is
            return fixed
    # Single dict - check if it's a GraphQL response
    elif isinstance(parsed_data, dict):  # ruff: ignore[collapsible-if]
        if "data" in parsed_data or "extensions" in parsed_data:
            return fixed
    return None


def repair_partially_broken_json(raw_text: str) -> str:
    """Attempt to repair partially broken JSON with multiple fallback strategies.

    Handles "half-bad" JSON by:
    1. First attempting json_repair on the whole content
    2. If that fails, tries to extract valid JSON objects from the text
    3. Falls back to wrapping content in an array if possible

    Args:
        raw_text: The potentially broken JSON string.

    Returns:
        A JSON-valid string, either repaired or best-effort fixed.
    """
    # Strategy 1: Direct repair attempt
    try:
        fixed: str = json_repair.repair_json(raw_text, logging=False)
        parsed_data = json.loads(fixed)
        result: str | None = _validate_repair_result(fixed, parsed_data)
        if result is not None:
            return result
    except ValueError, TypeError, json.JSONDecodeError:
        pass

    # Strategy 2: Try wrapping in array brackets and validate the result
    # Only use this if it produces valid GraphQL responses
    try:
        wrapped: str = f"[{raw_text}]"
        wrapped_data = json.loads(wrapped)
        # Validate that all items look like GraphQL responses
        if isinstance(wrapped_data, list) and wrapped_data:  # ruff:ignore[collapsible-if]
            # Check if all items have "data" or "extensions" (GraphQL response structure)
            if all(
                isinstance(item, dict) and ("data" in item or "extensions" in item)
                for item in wrapped_data
            ):
                return wrapped
    except ValueError, json.JSONDecodeError:
        pass

    # Strategy 3: Try to extract individual valid GraphQL response objects
    # Look for balanced braces and try to parse them, but only keep objects
    # that look like GraphQL responses (have "data" or "extensions" fields)
    valid_objects: list[dict[str, Any]] = []
    depth: int = 0
    current_obj: str = ""

    for char in raw_text:
        if char == "{":
            if depth == 0:
                current_obj = "{"
            else:
                current_obj += char
            depth += 1
        elif char == "}":
            depth -= 1
            current_obj += char
            if depth == 0 and current_obj.strip():
                try:
                    obj: dict[str, Any] = json.loads(current_obj)
                    # Only keep objects that look like GraphQL responses
                    # (have "data" field) or extension metadata (have "extensions")
                    if "data" in obj or "extensions" in obj:
                        valid_objects.append(obj)
                except ValueError, json.JSONDecodeError:
                    pass
                current_obj = ""
        elif depth > 0:
            current_obj += char

    if valid_objects:
        return json.dumps(valid_objects)

    # Strategy 4: Last resort - attempt repair on each line
    # Only keep lines that look like GraphQL responses
    lines: list[str] = raw_text.split("\n")
    valid_lines: list[dict[str, Any]] = []

    for line in lines:
        line: str = line.strip()  # ruff:ignore[redefined-loop-name]
        if line and line.startswith("{"):
            try:
                fixed_line: str = json_repair.repair_json(line, logging=False)
                obj = json.loads(fixed_line)
                # Only keep objects that look like GraphQL responses
                if "data" in obj or "extensions" in obj:
                    valid_lines.append(obj)
            except ValueError, TypeError, json.JSONDecodeError:
                pass

    if valid_lines:
        return json.dumps(valid_lines)

    # Final fallback: return the original text and let downstream handle it
    return raw_text


class Command(BaseCommand):
    """Import Twitch drop campaign data from a JSON file or directory."""

    help = "Import Twitch drop campaign data from a JSON file or directory"
    requires_migrations_checks = True

    def add_arguments(self, parser: CommandParser) -> None:
        """Populate the command with arguments."""
        parser.add_argument("path", type=str, help="Path to JSON file or directory")
        parser.add_argument(
            "--recursive",
            action="store_true",
            help="Recursively search directories for JSON files",
        )
        parser.add_argument(
            "--crash-on-error",
            dest="crash_on_error",
            action="store_true",
            help="Crash the command on first error instead of continuing",
        )
        parser.add_argument(
            "--verbose",
            action="store_true",
            help="Print per-file success messages",
        )
        parser.add_argument(
            "--skip-broken-moves",
            dest="skip_broken_moves",
            action="store_true",
            help=(
                "Do not move files to the broken directory on failures; useful"
                " during testing to avoid unnecessary file moves"
            ),
        )
        parser.add_argument(
            "--keep-files",
            dest="skip_completed_moves",
            action="store_true",
            help="Do not move successfully processed files to the imported directory",
        )

    def _validate_responses(
        self,
        responses: list[dict[str, Any]],
        file_path: Path,
        options: dict[str, Any],
    ) -> tuple[list[GraphQLResponse], Path | None]:
        """Validate GraphQL response data using Pydantic schema.

        Args:
            responses: List of raw GraphQL response dictionaries.
            file_path: Path to the file being processed.
            options: Command options.

        Returns:
            Tuple of validated Pydantic GraphQLResponse models and an optional
            broken directory path when the file was moved during validation.

        Raises:
            ValidationError: If response data fails Pydantic validation
                and crash-on-error is enabled.
        """
        valid_responses: list[GraphQLResponse] = []
        broken_dir: Path | None = None

        if isinstance(responses, list):
            for response_data in responses:
                if isinstance(response_data, dict):
                    try:
                        response: GraphQLResponse = GraphQLResponse.model_validate(
                            response_data,
                        )
                        valid_responses.append(response)

                    except ValidationError as e:
                        tqdm.write(
                            f"{Fore.RED}✗{Style.RESET_ALL} Validation failed for an entry in {file_path.name}: {e}",
                        )

                        # Move invalid inputs out of the hot path so future runs can progress.
                        if not options.get("skip_broken_moves"):
                            op_name: str | None = extract_operation_name_from_parsed(
                                response_data,
                            )
                            broken_dir = move_failed_validation_file(
                                file_path,
                                operation_name=op_name,
                            )

                            # Once the file has been moved, bail out so we don't try to move it again later.
                            return [], broken_dir

                        # optionally crash early to surface schema issues.
                        if options.get("crash_on_error"):
                            raise

                        continue

        return valid_responses, broken_dir

    def _save_if_changed(
        self,
        obj: Model,
        defaults: Mapping[str, ModelFieldValue],
    ) -> bool:
        """Save the model instance only when data actually changed.

        This prevents unnecessary updates and avoids touching fields like
        `updated_at` when the imported values are identical.

        Args:
            obj: The model instance to potentially update.
            defaults: Field values to apply.

        Returns:
            True if the object was saved, False if no changes were detected.
        """
        changed_fields: list[str] = []

        for field, new_value in defaults.items():
            if getattr(obj, field, None) != new_value:
                setattr(obj, field, new_value)
                changed_fields.append(field)

        if not changed_fields:
            return False

        obj.save(update_fields=changed_fields)
        return True

    def _save_campaign_if_changed(
        self,
        campaign_obj: DropCampaign,
        defaults: Mapping[str, ModelFieldValue],
    ) -> bool:
        """Save a campaign without replacing populated fields with empty values.

        Inventory and dashboard responses omit some descriptive fields that
        DropCampaignDetails provides. Replaying those responses in time order
        must not make those fields flap between empty and populated.

        Args:
            campaign_obj: The existing campaign to update.
            defaults: Incoming field values.

        Returns:
            True if the object was saved, False if no changes were detected.
        """
        return self._save_if_changed(
            campaign_obj,
            self._drop_empty_updates(
                campaign_obj,
                defaults,
                (
                    "account_link_url",
                    "api_status",
                    "description",
                    "details_url",
                    "end_at",
                    "event_based_drops",
                    "image_url",
                    "name",
                    "start_at",
                ),
            ),
        )

    def _save_time_based_drop_if_changed(
        self,
        drop_obj: TimeBasedDrop,
        defaults: Mapping[str, ModelFieldValue],
    ) -> bool:
        """Save a drop without replacing its populated name with an empty one.

        Args:
            drop_obj: The existing drop to update.
            defaults: Incoming field values.

        Returns:
            True if the object was saved, False if no changes were detected.
        """
        return self._save_if_changed(
            drop_obj,
            self._drop_empty_updates(drop_obj, defaults, ("name",)),
        )

    def _save_reward_campaign_if_changed(
        self,
        campaign_obj: RewardCampaign,
        defaults: Mapping[str, ModelFieldValue],
    ) -> bool:
        """Save a reward campaign without erasing populated descriptive fields.

        Args:
            campaign_obj: The existing reward campaign to update.
            defaults: Incoming field values.

        Returns:
            True if the object was saved, False if no changes were detected.
        """
        return self._save_if_changed(
            campaign_obj,
            self._drop_empty_updates(
                campaign_obj,
                defaults,
                (
                    "about_url",
                    "brand",
                    "ends_at",
                    "external_url",
                    "game",
                    "image_url",
                    "instructions",
                    "name",
                    "reward_value_url_param",
                    "starts_at",
                    "status",
                    "summary",
                ),
            ),
        )

    def _save_reward_if_changed(
        self,
        reward_obj: Reward,
        defaults: Mapping[str, ModelFieldValue],
    ) -> bool:
        """Save an individual reward without erasing populated fields.

        Args:
            reward_obj: The existing reward to update.
            defaults: Incoming field values.

        Returns:
            True if the object was saved, False if no changes were detected.
        """
        return self._save_if_changed(
            reward_obj,
            self._drop_empty_updates(
                reward_obj,
                defaults,
                (
                    "banner_image_url",
                    "earnable_until",
                    "name",
                    "redemption_instructions",
                    "redemption_url",
                    "thumbnail_image_url",
                ),
            ),
        )

    @staticmethod
    def _drop_empty_updates(
        obj: Model,
        defaults: Mapping[str, ModelFieldValue],
        field_names: tuple[str, ...],
    ) -> dict[str, ModelFieldValue]:
        """Ignore empty incoming values for fields that already have data.

        Args:
            obj: The existing model instance.
            defaults: Incoming field values.
            field_names: Fields that should never be cleared by an empty value.

        Returns:
            The filtered field values.
        """
        filtered: dict[str, ModelFieldValue] = dict(defaults)
        for field_name in field_names:
            if not filtered.get(field_name) and getattr(obj, field_name, None):
                filtered.pop(field_name, None)
        return filtered

    def _get_or_create_organization(self, org_data: OrganizationSchema) -> Organization:
        """Get or create an organization.

        Args:
            org_data: Organization data from Pydantic model.

        Returns:
            Organization instance.
        """
        cache: dict[str, Organization] = getattr(self, "_org_cache", {})
        if not hasattr(self, "_org_cache"):
            self._org_cache = cache

        cached_org: Organization | None = cache.get(org_data.twitch_id)
        if cached_org is not None:
            self._save_if_changed(cached_org, {"name": org_data.name})
            return cached_org

        org_obj: Organization | None = Organization.objects.filter(
            twitch_id=org_data.twitch_id,
        ).first()
        _created: bool = org_obj is None
        if org_obj is None:
            org_obj = Organization.objects.create(
                twitch_id=org_data.twitch_id,
                name=org_data.name,
            )
            tqdm.write(
                f"{Fore.GREEN}✓{Style.RESET_ALL} Created new organization: {org_data.name}",
            )
        else:
            self._save_if_changed(org_obj, {"name": org_data.name})

        cache[org_data.twitch_id] = org_obj

        return org_obj

    def _get_or_create_game(
        self,
        game_data: GameSchema,
        campaign_org_obj: Organization | None,
    ) -> Game:
        """Get or create a game using correct owner organization.

        Args:
            game_data: Game data from Pydantic model.
            campaign_org_obj: Organization that owns the campaign (fallback).

        Returns:
            Game instance.
        """
        # Collect all possible owner organizations
        owner_orgs = set()
        if hasattr(game_data, "owner_organization") and game_data.owner_organization:
            owner_org_data = game_data.owner_organization
            if isinstance(owner_org_data, dict):
                owner_org_data = OrganizationSchema.model_validate(owner_org_data)
            owner_orgs.add(self._get_or_create_organization(owner_org_data))
        # Add campaign organization as fallback only when provided
        if campaign_org_obj:
            owner_orgs.add(campaign_org_obj)

        cache: dict[str, Game] = getattr(self, "_game_cache", {})
        if not hasattr(self, "_game_cache"):
            self._game_cache = cache

        defaults: dict[str, ModelFieldValue] = {
            "display_name": game_data.display_name or (game_data.name or ""),
            "name": game_data.name or "",
            "slug": game_data.slug or "",
            "box_art": game_data.box_art_url or "",
        }
        # Dashboard/inventory responses can omit slug and box art entirely.
        # Never replace populated values with those missing fields.
        partial_defaults: dict[str, ModelFieldValue] = {}
        if game_data.display_name:
            partial_defaults["display_name"] = game_data.display_name
        if game_data.name:
            partial_defaults["name"] = game_data.name
        if game_data.slug:
            partial_defaults["slug"] = game_data.slug
        if game_data.box_art_url:
            partial_defaults["box_art"] = game_data.box_art_url

        cached_game: Game | None = cache.get(game_data.twitch_id)
        if cached_game is not None:
            if owner_orgs:
                cached_game.owners.add(*owner_orgs)
            self._save_if_changed(cached_game, partial_defaults)
            return cached_game

        game_obj: Game | None = Game.objects.filter(
            twitch_id=game_data.twitch_id,
        ).first()
        created: bool = game_obj is None
        if game_obj is None:
            game_obj = Game.objects.create(
                twitch_id=game_data.twitch_id,
                **defaults,
            )
        # Set owners (ManyToMany)
        if created or owner_orgs:
            game_obj.owners.add(*owner_orgs)
        if not created:
            self._save_if_changed(game_obj, partial_defaults)
        else:
            tqdm.write(
                f"{Fore.GREEN}✓{Style.RESET_ALL} Created new game: {game_data.display_name}",
            )
        self._download_game_box_art(game_obj, game_obj.box_art)
        cache[game_data.twitch_id] = game_obj
        return game_obj

    def _download_game_box_art(self, game_obj: Game, box_art_url: str | None) -> None:
        """Download and cache Twitch box art locally when possible."""
        if image_tasks_suppressed():
            return
        if not box_art_url:
            return
        if not is_twitch_box_art_url(box_art_url):
            return
        if game_obj.box_art_file and getattr(game_obj.box_art_file, "name", ""):
            return

        normalized_url: str = normalize_twitch_image_url(box_art_url)
        parsed_url = urlparse(normalized_url)
        suffix: str = Path(parsed_url.path).suffix or ".jpg"
        file_name: str = f"{game_obj.twitch_id}{suffix}"

        try:
            response = httpx.get(normalized_url, timeout=20)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            tqdm.write(
                f"{Fore.YELLOW}!{Style.RESET_ALL} Failed to download box art for {game_obj.twitch_id}: {exc}",
            )
            return

        if game_obj.box_art_file is None:
            return

        save_file_field(
            game_obj.box_art_file,
            file_name,
            ContentFile(response.content),
        )

    def _get_or_create_channel(self, channel_info: ChannelInfoSchema) -> Channel:
        """Get or create a channel.

        Args:
            channel_info: Channel info from Pydantic model.

        Returns:
            Channel instance.
        """
        # Use name as display_name fallback if displayName is None
        incoming_display_name: str = channel_info.display_name or channel_info.name

        display_name, display_names = merge_channel_names(
            "",
            None,
            incoming_display_name,
            channel_info.name,
        )
        defaults: dict[str, ModelFieldValue] = {
            "name": channel_info.name,
            "display_name": display_name,
            "display_names": display_names,
        }

        cache: dict[str, Channel] = getattr(self, "_channel_cache", {})
        if not hasattr(self, "_channel_cache"):
            self._channel_cache = cache

        cached_channel: Channel | None = cache.get(channel_info.twitch_id)
        if cached_channel is not None:
            display_name, display_names = merge_channel_names(
                cached_channel.display_name,
                cached_channel.display_names,
                incoming_display_name,
                channel_info.name,
            )
            self._save_if_changed(
                cached_channel,
                {
                    "name": channel_info.name,
                    "display_name": display_name,
                    "display_names": display_names,
                },
            )
            return cached_channel

        channel_obj, created = Channel.objects.get_or_create(
            twitch_id=channel_info.twitch_id,
            defaults=defaults,
        )
        if not created:
            display_name, display_names = merge_channel_names(
                channel_obj.display_name,
                channel_obj.display_names,
                incoming_display_name,
                channel_info.name,
            )
            self._save_if_changed(
                channel_obj,
                {
                    "name": channel_info.name,
                    "display_name": display_name,
                    "display_names": display_names,
                },
            )
        else:
            tqdm.write(
                f"{Fore.GREEN}✓{Style.RESET_ALL} Created new channel: {incoming_display_name}",
            )

        cache[channel_info.twitch_id] = channel_obj
        return channel_obj

    def process_responses(  # ruff:ignore[too-many-statements, too-many-locals]
        self,
        responses: list[dict[str, Any]],
        file_path: Path,
        options: dict[str, Any],
    ) -> tuple[bool, Path | None]:
        """Process, validate, and import campaign data from GraphQL responses.

        Args:
            responses: List of raw GraphQL response dictionaries to process.
            file_path: Path to the file being processed.
            options: Command options dictionary.


        Returns:
            Tuple of (success flag, broken directory path if moved).

        Raises:
            ValueError: If datetime parsing fails for campaign dates and
                crash-on-error is enabled.
        """
        valid_responses, broken_dir = self._validate_responses(
            responses=responses,
            file_path=file_path,
            options=options,
        )

        if broken_dir is not None:
            # File already moved due to validation failure; signal caller to skip further handling.
            return False, broken_dir

        observation_timestamp: datetime = (
            options.get("observation_timestamp") or timezone.now()
        )

        for response in valid_responses:
            # Process reward campaigns first so they are imported even when the
            # response carries no drop campaigns.
            if response.data.reward_campaigns_available_to_user:
                self._process_reward_campaigns(
                    reward_campaigns=response.data.reward_campaigns_available_to_user,
                    options=options,
                )

            campaigns_to_process: list[DropCampaignSchema] = []

            # Source 1: User or CurrentUser field (handles plural, singular, inventory)
            user_obj: CurrentUserSchema | None = (
                response.data.current_user or response.data.user
            )
            if user_obj and user_obj.drop_campaigns:
                campaigns_to_process.extend(user_obj.drop_campaigns)

            # Source 2: Channel field (viewer drop campaigns)
            channel_obj = response.data.channel
            if channel_obj and channel_obj.viewer_drop_campaigns:
                if isinstance(channel_obj.viewer_drop_campaigns, list):
                    campaigns_to_process.extend(channel_obj.viewer_drop_campaigns)
                else:
                    campaigns_to_process.append(channel_obj.viewer_drop_campaigns)

            if not campaigns_to_process:
                continue

            for drop_campaign in campaigns_to_process:
                campaign_cache: dict[str, DropCampaign] = getattr(
                    self,
                    "_campaign_cache",
                    {},
                )
                if not hasattr(self, "_campaign_cache"):
                    self._campaign_cache = campaign_cache

                campaign_obj: DropCampaign | None = campaign_cache.get(
                    drop_campaign.twitch_id,
                )
                if campaign_obj is None:
                    campaign_obj = DropCampaign.objects.filter(
                        twitch_id=drop_campaign.twitch_id,
                    ).first()
                    if campaign_obj is not None:
                        campaign_cache[drop_campaign.twitch_id] = campaign_obj

                if (
                    campaign_obj is not None
                    and campaign_obj.last_seen_at is not None
                    and campaign_obj.last_seen_at > observation_timestamp
                ):
                    # This file is older than the newest observation we already
                    # applied for this campaign. Replaying it would rewind data.
                    continue

                # Handle campaigns without owner (e.g., from Inventory operation)
                owner_data: OrganizationSchema | None = getattr(
                    drop_campaign,
                    "owner",
                    None,
                )
                org_obj: Organization | None = None
                if owner_data:
                    org_obj = self._get_or_create_organization(org_data=owner_data)

                game_obj: Game = self._get_or_create_game(
                    game_data=drop_campaign.game,
                    campaign_org_obj=org_obj,
                )

                start_at_dt: datetime | None = parse_date(drop_campaign.start_at)
                end_at_dt: datetime | None = parse_date(drop_campaign.end_at)

                if start_at_dt is None or end_at_dt is None:
                    tqdm.write(
                        f"{Fore.RED}✗{Style.RESET_ALL} Invalid datetime in campaign: {drop_campaign.name}",
                    )
                    if options.get("crash_on_error"):
                        msg: str = f"Failed to parse datetime for campaign {drop_campaign.name}"
                        raise ValueError(msg)
                    continue

                defaults: dict[str, ModelFieldValue] = {
                    "name": drop_campaign.name,
                    "description": drop_campaign.description,
                    "image_url": normalize_twitch_image_url(drop_campaign.image_url),
                    "game": game_obj,
                    "start_at": start_at_dt,
                    "end_at": end_at_dt,
                    "details_url": drop_campaign.details_url,
                    "account_link_url": drop_campaign.account_link_url,
                    "api_status": drop_campaign.status,
                    "is_account_connected": drop_campaign.self.is_account_connected,
                    "last_seen_at": observation_timestamp,
                }
                if org_obj is not None:
                    defaults["owner"] = org_obj
                if drop_campaign.event_based_drops is not None:
                    defaults["event_based_drops"] = drop_campaign.event_based_drops

                created: bool = campaign_obj is None
                if campaign_obj is None:
                    campaign_obj = DropCampaign.objects.create(
                        twitch_id=drop_campaign.twitch_id,
                        **defaults,
                    )
                else:
                    self._save_campaign_if_changed(campaign_obj, defaults)
                campaign_cache[drop_campaign.twitch_id] = campaign_obj
                if created:
                    tqdm.write(
                        f"{Fore.GREEN}✓{Style.RESET_ALL} Created new campaign: {drop_campaign.name}",
                    )

                # # Always run additional commands after import
                # call_command("download_box_art")
                # call_command("download_campaign_images")
                # call_command("convert_images_to_modern_formats")
                # # After all downloads and processing, mark as fully imported
                if campaign_obj and not campaign_obj.is_fully_imported:
                    campaign_obj.is_fully_imported = True
                    campaign_obj.save(update_fields=["is_fully_imported"])

                action: Literal["Imported new", "Updated"] = (
                    "Imported new" if created else "Updated"
                )
                tqdm.write(
                    f"{Fore.GREEN}✓{Style.RESET_ALL} {action} campaign: {drop_campaign.name}",
                )

                if (
                    response.extensions
                    and response.extensions.operation_name
                    and response.extensions.operation_name
                    not in campaign_obj.operation_names
                ):
                    campaign_obj.operation_names.append(
                        response.extensions.operation_name,
                    )
                    campaign_obj.save(update_fields=["operation_names"])

                if drop_campaign.time_based_drops:
                    self._process_time_based_drops(
                        time_based_drops_schema=drop_campaign.time_based_drops,
                        campaign_obj=campaign_obj,
                    )

                # Process allowed channels from the campaign's ACL
                if drop_campaign.allow:
                    self._process_allowed_channels(
                        campaign_obj=campaign_obj,
                        allow_schema=drop_campaign.allow,
                    )

        return True, None

    def _process_time_based_drops(
        self,
        time_based_drops_schema: list[TimeBasedDropSchema],
        campaign_obj: DropCampaign,
    ) -> None:
        """Process time-based drops for a campaign.

        Args:
            time_based_drops_schema: List of TimeBasedDrop Pydantic schemas.
            campaign_obj: The DropCampaign database object.
        """
        for drop_schema in time_based_drops_schema:
            start_at_dt: datetime | None = parse_date(drop_schema.start_at)
            end_at_dt: datetime | None = parse_date(drop_schema.end_at)

            drop_defaults: dict[str, ModelFieldValue] = {
                "campaign": campaign_obj,
                "name": drop_schema.name,
                "required_subs": drop_schema.required_subs,
            }

            if drop_schema.required_minutes_watched is not None:
                drop_defaults["required_minutes_watched"] = (
                    drop_schema.required_minutes_watched
                )
            if drop_schema.precondition_drops is not None:
                drop_defaults["precondition_drops"] = drop_schema.precondition_drops
            if drop_schema.repeat is not None:
                drop_defaults["repeat"] = drop_schema.repeat
            if start_at_dt is not None:
                drop_defaults["start_at"] = start_at_dt
            if end_at_dt is not None:
                drop_defaults["end_at"] = end_at_dt

            drop_obj: TimeBasedDrop | None
            drop_cache: dict[str, TimeBasedDrop] = getattr(self, "_drop_cache", {})
            if not hasattr(self, "_drop_cache"):
                self._drop_cache = drop_cache

            cached_drop: TimeBasedDrop | None = drop_cache.get(drop_schema.twitch_id)
            if cached_drop is not None:
                self._save_time_based_drop_if_changed(cached_drop, drop_defaults)
                drop_obj = cached_drop
                created = False
            else:
                drop_obj = TimeBasedDrop.objects.filter(
                    twitch_id=drop_schema.twitch_id,
                ).first()
                created = drop_obj is None
                if drop_obj is None:
                    drop_obj = TimeBasedDrop.objects.create(
                        twitch_id=drop_schema.twitch_id,
                        **drop_defaults,
                    )
                else:
                    self._save_time_based_drop_if_changed(drop_obj, drop_defaults)
                drop_cache[drop_schema.twitch_id] = drop_obj
            if created:
                tqdm.write(
                    f"{Fore.GREEN}✓{Style.RESET_ALL} Created TimeBasedDrop: {drop_schema.name}",
                )

            self._process_benefit_edges(
                benefit_edges_schema=drop_schema.benefit_edges,
                drop_obj=drop_obj,
            )

    def _get_or_update_benefit(self, benefit_schema: DropBenefitSchema) -> DropBenefit:
        """Return a DropBenefit, creating or updating as needed."""
        cache: dict[str, DropBenefit] = getattr(self, "_benefit_cache", {})
        if not hasattr(self, "_benefit_cache"):
            self._benefit_cache = cache

        distribution_type: str | None = benefit_schema.distribution_type
        benefit_defaults: dict[str, ModelFieldValue] = {
            "name": benefit_schema.name,
            "image_asset_url": normalize_twitch_image_url(
                benefit_schema.image_asset_url,
            ),
        }
        if benefit_schema.entitlement_limit is not None:
            benefit_defaults["entitlement_limit"] = benefit_schema.entitlement_limit
        if benefit_schema.is_ios_available is not None:
            benefit_defaults["is_ios_available"] = benefit_schema.is_ios_available
        if distribution_type is not None:
            benefit_defaults["distribution_type"] = distribution_type.strip()

        if benefit_schema.created_at:
            created_at_dt: datetime | None = parse_date(benefit_schema.created_at)
            if created_at_dt:
                benefit_defaults["created_at"] = created_at_dt

        if benefit_schema.game:
            game_id: str | None = benefit_schema.game.get("id")
            if isinstance(game_id, str) and game_id:
                game_obj: Game | None = getattr(self, "_game_cache", {}).get(game_id)
                if game_obj is None:
                    game_obj = Game.objects.filter(twitch_id=game_id).first()
                if game_obj is not None:
                    benefit_defaults["game"] = game_obj

        if benefit_schema.owner_organization:
            owner_org_data = OrganizationSchema.model_validate(
                benefit_schema.owner_organization,
            )
            benefit_defaults["owner_organization"] = self._get_or_create_organization(
                org_data=owner_org_data,
            )

        cached_benefit: DropBenefit | None = cache.get(benefit_schema.twitch_id)
        if cached_benefit is not None:
            self._save_benefit_if_changed(cached_benefit, benefit_defaults)
            return cached_benefit

        benefit_obj: DropBenefit | None = DropBenefit.objects.filter(
            twitch_id=benefit_schema.twitch_id,
        ).first()
        created: bool = benefit_obj is None
        if benefit_obj is None:
            benefit_obj = DropBenefit.objects.create(
                twitch_id=benefit_schema.twitch_id,
                **benefit_defaults,
            )
        else:
            self._save_benefit_if_changed(benefit_obj, benefit_defaults)
        if created:
            tqdm.write(
                f"{Fore.GREEN}✓{Style.RESET_ALL} Created DropBenefit: {benefit_schema.name}",
            )

        cache[benefit_schema.twitch_id] = benefit_obj

        return benefit_obj

    def _save_benefit_if_changed(
        self,
        benefit_obj: DropBenefit,
        defaults: Mapping[str, ModelFieldValue],
    ) -> bool:
        """Save a benefit without replacing populated fields with empty values.

        Args:
            benefit_obj: The existing benefit to update.
            defaults: Incoming field values.

        Returns:
            True if the object was saved, False otherwise.
        """
        filtered = self._drop_empty_updates(
            benefit_obj,
            defaults,
            (
                "distribution_type",
                "image_asset_url",
                "name",
            ),
        )
        if not prefer_earliest_benefit_snapshot(
            benefit_obj.created_at,
            filtered.get("created_at"),
        ):
            filtered.pop("created_at", None)
            filtered.pop("is_ios_available", None)
        return self._save_if_changed(benefit_obj, filtered)

    def _process_benefit_edges(
        self,
        benefit_edges_schema: list[DropBenefitEdgeSchema],
        drop_obj: TimeBasedDrop,
    ) -> None:
        """Process benefit edges for a time-based drop.

        Args:
            benefit_edges_schema: List of DropBenefitEdge Pydantic schemas.
            drop_obj: The TimeBasedDrop database object.
        """
        for edge_schema in benefit_edges_schema:
            benefit_schema: DropBenefitSchema = edge_schema.benefit

            benefit_obj: DropBenefit = self._get_or_update_benefit(
                benefit_schema=benefit_schema,
            )

            defaults: dict[str, ModelFieldValue] = {
                "entitlement_limit": edge_schema.entitlement_limit,
            }
            if edge_schema.claim_count is not None:
                defaults["claim_count"] = edge_schema.claim_count

            edge_cache: dict[tuple[int, int], DropBenefitEdge] = getattr(
                self,
                "_edge_cache",
                {},
            )
            if not hasattr(self, "_edge_cache"):
                self._edge_cache = edge_cache

            cache_key: tuple[int, int] = (int(drop_obj.pk), int(benefit_obj.pk))
            cached_edge: DropBenefitEdge | None = edge_cache.get(cache_key)
            if cached_edge is not None:
                self._save_if_changed(cached_edge, defaults)
                continue

            edge_obj: DropBenefitEdge | None = DropBenefitEdge.objects.filter(
                drop=drop_obj,
                benefit=benefit_obj,
            ).first()
            created: bool = edge_obj is None
            if edge_obj is None:
                edge_obj = DropBenefitEdge.objects.create(
                    drop=drop_obj,
                    benefit=benefit_obj,
                    **defaults,
                )
            else:
                self._save_if_changed(edge_obj, defaults)
            edge_cache[cache_key] = edge_obj
            if created:
                tqdm.write(
                    f"{Fore.GREEN}✓{Style.RESET_ALL} Linked benefit: {benefit_schema.name} → {drop_obj.name}",
                )

    def _process_allowed_channels(
        self,
        campaign_obj: DropCampaign,
        allow_schema: DropCampaignACLSchema,
    ) -> None:
        """Process allowed channels for a drop campaign.

        Updates the campaign's allow_is_enabled flag and M2M relationship
        with allowed channels from the ACL schema.

        Args:
            campaign_obj: The DropCampaign database object.
            allow_schema: The DropCampaignACL Pydantic schema.
        """
        # Update the allow_is_enabled flag if changed
        # Default to True if is_enabled is None (API doesn't always provide this field)
        if (
            allow_schema.is_enabled is not None
            and campaign_obj.allow_is_enabled != allow_schema.is_enabled
        ):
            campaign_obj.allow_is_enabled = allow_schema.is_enabled
            campaign_obj.save(update_fields=["allow_is_enabled"])

        # Get or create all channels and collect them
        # Only update the M2M relationship if we have channel data from the API.
        # This prevents clearing existing channel associations when the API returns
        # no channels (which can happen for disabled campaigns or incomplete responses).
        channel_objects: list[Channel] = []
        if allow_schema.channels is not None:
            for channel_schema in allow_schema.channels:
                channel_obj: Channel = self._get_or_create_channel(
                    channel_info=channel_schema,
                )
                channel_objects.append(channel_obj)

            acl_cache: dict[int, frozenset[int]] = getattr(
                self,
                "_allow_channels_cache",
                {},
            )
            if not hasattr(self, "_allow_channels_cache"):
                self._allow_channels_cache = acl_cache

            desired_ids: frozenset[int] = frozenset(
                int(channel.pk) for channel in channel_objects
            )
            campaign_pk: int = int(campaign_obj.pk)
            if acl_cache.get(campaign_pk) != desired_ids:
                # An explicit empty list clears the ACL; null means "unknown".
                campaign_obj.allow_channels.set(channel_objects)
                acl_cache[campaign_pk] = desired_ids

    def _process_reward_campaigns(
        self,
        reward_campaigns: list[RewardCampaignSchema],
        options: dict[str, Any],
    ) -> None:
        """Process reward campaigns from the API response.

        Args:
            reward_campaigns: List of RewardCampaign Pydantic schemas.
            options: Command options dictionary.

        Raises:
            ValueError: If datetime parsing fails for campaign dates and
                crash-on-error is enabled.
        """
        observation_timestamp: datetime = (
            options.get("observation_timestamp") or timezone.now()
        )

        for reward_campaign in reward_campaigns:
            existing_reward: RewardCampaign | None = RewardCampaign.objects.filter(
                twitch_id=reward_campaign.twitch_id,
            ).first()
            if (
                existing_reward is not None
                and existing_reward.last_seen_at is not None
                and existing_reward.last_seen_at > observation_timestamp
            ):
                continue

            starts_at_dt: datetime | None = parse_date(reward_campaign.starts_at)
            ends_at_dt: datetime | None = parse_date(reward_campaign.ends_at)

            if starts_at_dt is None or ends_at_dt is None:
                tqdm.write(
                    f"{Fore.RED}✗{Style.RESET_ALL} Invalid datetime in reward campaign: {reward_campaign.name}",
                )
                if options.get("crash_on_error"):
                    msg: str = f"Failed to parse datetime for reward campaign {reward_campaign.name}"
                    raise ValueError(msg)
                continue

            # Handle game reference if present
            game_obj: Game | None = None
            if reward_campaign.game:
                # The game field in reward campaigns is a dict, not a full GameSchema
                # We'll try to find an existing game by twitch_id if available
                game_id = reward_campaign.game.get("id")
                if game_id:
                    try:
                        game_obj = Game.objects.get(twitch_id=game_id)
                    except Game.DoesNotExist:
                        if options.get("verbose"):
                            tqdm.write(
                                f"{Fore.YELLOW}→{Style.RESET_ALL} Game not found for reward campaign: {game_id}",
                            )

            defaults: dict[str, ModelFieldValue] = {
                "name": reward_campaign.name,
                "brand": reward_campaign.brand,
                "starts_at": starts_at_dt,
                "ends_at": ends_at_dt,
                "status": reward_campaign.status,
                "summary": reward_campaign.summary,
                "instructions": reward_campaign.instructions,
                "external_url": reward_campaign.external_url,
                "reward_value_url_param": reward_campaign.reward_value_url_param,
                "about_url": reward_campaign.about_url,
                "is_sitewide": reward_campaign.is_sitewide,
                "game": game_obj,
                "image_url": normalize_twitch_image_url(
                    reward_campaign.image.image1x_url if reward_campaign.image else "",
                ),
                "last_seen_at": observation_timestamp,
            }

            reward_obj, created = RewardCampaign.objects.get_or_create(
                twitch_id=reward_campaign.twitch_id,
                defaults=defaults,
            )

            updated: bool = False
            if not created:
                updated = self._save_reward_campaign_if_changed(reward_obj, defaults)

            if created or updated:
                action: Literal["Imported new", "Updated"] = (
                    "Imported new" if created else "Updated"
                )
                display_name = (
                    f"{reward_campaign.brand}: {reward_campaign.name}"
                    if reward_campaign.brand
                    else reward_campaign.name
                )
                tqdm.write(
                    f"{Fore.GREEN}✓{Style.RESET_ALL} {action} reward campaign: {display_name}",
                )

            # Sync individual rewards; when updating an existing campaign the
            # incoming reward list is authoritative, so drop stale entries.
            self._sync_reward_campaign_rewards(
                campaign_obj=reward_obj,
                reward_schemas=reward_campaign.rewards,
                options=options,
                delete_stale=not created,
            )

    def _sync_reward_campaign_rewards(
        self,
        campaign_obj: RewardCampaign,
        reward_schemas: list[RewardSchema],
        options: dict[str, Any],
        *,
        delete_stale: bool = False,
    ) -> None:
        """Create/update the individual rewards belonging to a reward campaign.

        Args:
            campaign_obj: The parent RewardCampaign.
            reward_schemas: Validated individual rewards from the API response.
            options: Command options dictionary (uses "verbose").
            delete_stale: If True, delete rewards that are no longer part of
                the incoming reward list (full update semantics).
        """
        incoming_ids: list[str] = []
        for reward_schema in reward_schemas:
            self._process_reward_campaign_reward(
                reward_schema=reward_schema,
                campaign_obj=campaign_obj,
                options=options,
            )
            incoming_ids.append(reward_schema.twitch_id)

        if delete_stale and incoming_ids:
            campaign_obj.rewards.exclude(twitch_id__in=incoming_ids).delete()  # pyright: ignore[reportAttributeAccessIssue]

    def _process_reward_campaign_reward(
        self,
        reward_schema: RewardSchema,
        campaign_obj: RewardCampaign,
        options: dict[str, Any],
    ) -> None:
        """Create or update a single reward inside a reward campaign.

        Args:
            reward_schema: A validated individual reward schema.
            campaign_obj: The parent RewardCampaign.
            options: Command options dictionary (uses "verbose").
        """
        earnable_until_dt: datetime | None = (
            parse_date(reward_schema.earnable_until)
            if reward_schema.earnable_until
            else None
        )

        defaults: dict[str, Any] = {
            "reward_campaign": campaign_obj,
            "name": reward_schema.name,
            "banner_image_url": normalize_twitch_image_url(
                reward_schema.banner_image.image1x_url
                if reward_schema.banner_image
                else "",
            ),
            "thumbnail_image_url": normalize_twitch_image_url(
                reward_schema.thumbnail_image.image1x_url
                if reward_schema.thumbnail_image
                else "",
            ),
            "earnable_until": earnable_until_dt,
            "redemption_instructions": reward_schema.redemption_instructions,
            "redemption_url": reward_schema.redemption_url,
        }

        reward_obj, created = Reward.objects.get_or_create(
            twitch_id=reward_schema.twitch_id,
            defaults=defaults,
        )
        if not created:
            self._save_reward_if_changed(reward_obj, defaults)

        if options.get("verbose") and created:
            tqdm.write(
                f"{Fore.GREEN}✓{Style.RESET_ALL} Created reward: {reward_schema.name}",
            )

    def _dispatch_path_processing(
        self,
        input_path: Path,
        options: dict,
    ) -> None:
        """Dispatch processing based on whether the path is a file or directory.

        Args:
            input_path: Resolved path to process.
            options: Command options.

        Raises:
            CommandError: If the path does not exist.
        """
        if input_path.is_file():
            self.process_file(file_path=input_path, options=options)
        elif input_path.is_dir():
            self.process_json_files(input_path=input_path, options=options)
        else:
            msg: str = f"Path does not exist: {input_path}"
            raise CommandError(msg)

    def handle(self, *args, **options) -> None:  # ruff:ignore[unused-method-argument]
        """Main entry point for the command."""
        colorama_init(autoreset=True)

        input_path: Path = Path(options["path"]).resolve()

        try:
            self._dispatch_path_processing(input_path, options)
        except KeyboardInterrupt:
            tqdm.write(self.style.WARNING("\n\nInterrupted by user!"))
            tqdm.write(self.style.WARNING("Shutting down gracefully..."))
            sys.exit(130)  # 128 + 2 (Keyboard Interrupt)

    def _process_single_file_result(
        self,
        file_path: Path,
        options: dict,
        progress_bar: tqdm,
    ) -> tuple[int, int, int]:
        """Process a single file result and update progress output.

        Args:
            file_path: Path to the JSON file.
            options: Command options.
            progress_bar: tqdm progress bar instance.

        Returns:
            Tuple of (success_increment, failed_increment, error_increment).
        """
        try:
            result: dict[str, bool | str] = self.process_file_worker(
                file_path=file_path,
                options=options,
            )
        except (OSError, ValueError, KeyError) as e:
            progress_bar.write(
                f"{Fore.RED}✗{Style.RESET_ALL} {file_path.name} (error: {e})",
            )
            return 0, 0, 1

        if result["success"]:
            if options.get("verbose"):
                progress_bar.write(
                    f"{Fore.GREEN}✓{Style.RESET_ALL} {file_path.name}",
                )
            return 1, 0, 0

        reason: bool | str | None = (
            result.get("reason") if isinstance(result, dict) else None
        )
        if reason:
            progress_bar.write(
                f"{Fore.RED}✗{Style.RESET_ALL} "
                f"{file_path.name} → {result['broken_dir']}/"
                f"{file_path.name} ({reason})",
            )
        else:
            progress_bar.write(
                f"{Fore.RED}✗{Style.RESET_ALL} "
                f"{file_path.name} → {result['broken_dir']}/"
                f"{file_path.name}",
            )
        return 0, 1, 0

    def process_json_files(self, input_path: Path, options: dict) -> None:
        """Process multiple JSON files in a directory.

        Args:
            input_path: Path to the directory containing JSON files
            options: Command options
        """
        json_files: list[Path] = self.collect_json_files(options, input_path)
        tqdm.write(f"Found {len(json_files)} JSON files to process\n")

        success_count = 0
        failed_count = 0
        error_count = 0

        with tqdm(
            total=len(json_files),
            desc="Processing",
            unit="file",
            bar_format=(
                "{l_bar}{bar}| {n_fmt}/{total_fmt} [{elapsed}<{remaining}, {rate_fmt}]"
            ),
            colour="green",
            dynamic_ncols=True,
        ) as progress_bar:
            for file_path in json_files:
                s_inc, f_inc, e_inc = self._process_single_file_result(
                    file_path=file_path,
                    options=options,
                    progress_bar=progress_bar,
                )
                success_count += s_inc
                failed_count += f_inc
                error_count += e_inc

                # Update postfix with statistics
                progress_bar.set_postfix_str(
                    f"✓ {success_count} | ✗ {failed_count + error_count}",
                    refresh=True,
                )
                progress_bar.update(1)

        self.print_processing_summary(
            json_files,
            success_count,
            failed_count,
            error_count,
        )

    def print_processing_summary(
        self,
        json_files: list[Path],
        success_count: int,
        failed_count: int,
        error_count: int,
    ) -> None:
        """Print a summary of the batch processing results.

        Args:
            json_files: List of JSON file paths that were processed.
            success_count: Number of files processed successfully.
            failed_count: Number of files that failed validation and were
                moved.
            error_count: Number of files that encountered unexpected errors.
        """
        tqdm.write("\n" + "=" * 50)
        tqdm.write(self.style.SUCCESS(f"✓ Successfully processed: {success_count}"))
        if failed_count > 0:
            tqdm.write(self.style.WARNING(f"✗ Validation failed: {failed_count}"))
        if error_count > 0:
            tqdm.write(self.style.ERROR(f"✗ Errors: {error_count}"))
        tqdm.write(f"Total: {len(json_files)}")
        tqdm.write("=" * 50)

    def _detect_campaign_structure(self, response: dict[str, Any]) -> str | None:
        """Detect which campaign structure is present in the response.

        Used for organizing/categorizing files by their response type.

        Supported structures:
        - "user_drop_campaign": {"data": {"user": {"dropCampaign": {...}}}}
        - "current_user_drop_campaigns": {"data": {"currentUser": {"dropCampaigns": [...]}}}
        - "inventory_campaigns": {"data": {"currentUser": {"inventory": {"dropCampaignsInProgress": [...]}}}}
        - "channel_viewer_campaigns": {"data": {"channel": {"viewerDropCampaigns": [...] or {...}}}}

        Args:
            response: The parsed JSON response from Twitch API.

        Returns:
            String identifier of the structure type, or None if no campaign structure found.
        """
        if not isinstance(response, dict) or "data" not in response:
            return None

        data: dict[str, Any] = response["data"]

        # Check structures in order of specificity
        # Structure: {"data": {"user": {"dropCampaign": {...}}}}
        if (
            "user" in data
            and isinstance(data["user"], dict)
            and "dropCampaign" in data["user"]
            and data["user"]["dropCampaign"]
        ):
            return "user_drop_campaign"

        # Structure: {"data": {"currentUser": {...}}}
        if "currentUser" in data and isinstance(data["currentUser"], dict):
            current_user: dict[str, Any] = data["currentUser"]

            # Structure: {"data": {"currentUser": {"inventory": {"dropCampaignsInProgress": [...]}}}}
            if (
                "inventory" in current_user
                and isinstance(current_user["inventory"], dict)
                and "dropCampaignsInProgress" in current_user["inventory"]
                and current_user["inventory"]["dropCampaignsInProgress"]
            ):
                return "inventory_campaigns"

            # Structure: {"data": {"currentUser": {"dropCampaigns": [...]}}}
            if "dropCampaigns" in current_user and isinstance(
                current_user["dropCampaigns"],
                list,
            ):
                return "current_user_drop_campaigns"

        # Structure: {"data": {"channel": {"viewerDropCampaigns": [...] or {...}}}}
        if "channel" in data and isinstance(data["channel"], dict):
            channel: dict[str, Any] = data["channel"]
            if channel.get("viewerDropCampaigns"):
                return "channel_viewer_campaigns"

        return None

    def collect_json_files(self, options: dict, input_path: Path) -> list[Path]:
        """Collect JSON files from the specified directory.

        Args:
            options: Command options
            input_path: Path to the directory

        Returns:
            List of JSON file paths
        """
        json_files: list[Path] = []
        if options.get("recursive"):
            for root, _dirs, files in os.walk(input_path):
                root_path = Path(root)
                json_files.extend(
                    root_path / file for file in files if file.endswith(".json")
                )
        else:
            json_files = [
                f for f in input_path.iterdir() if f.is_file() and f.suffix == ".json"
            ]
        return json_files

    def _normalize_responses(
        self,
        parsed_json: JSONReturnType | tuple[JSONReturnType, list[dict[str, str]]] | str,
    ) -> list[dict[str, Any]]:
        """Normalize various parsed JSON shapes into a list of dict responses.

        Handles:
        - Single dict response: {"data": {...}}
        - List of responses: [{"data": {...}}, {"data": {...}}]
        - Batched format: {"responses": [{"data": {...}}, {"data": {...}}]}
        - Tuple from json_repair: (data, repair_log)

        Args:
            parsed_json: The parsed JSON data from the file.

        Returns:
            A list of response dictionaries.
        """
        if isinstance(parsed_json, dict):
            # Check for batched format: {"responses": [...]}
            if "responses" in parsed_json and isinstance(
                parsed_json["responses"],
                list,
            ):
                return [
                    item for item in parsed_json["responses"] if isinstance(item, dict)
                ]
            # Single response: {"data": {...}}
            return [parsed_json]
        if isinstance(parsed_json, list):
            return [item for item in parsed_json if isinstance(item, dict)]
        if isinstance(parsed_json, tuple):
            # json_repair returns (data, repair_log). Normalize based on the data portion.
            if len(parsed_json) > 0:
                return self._normalize_responses(parsed_json[0])
            return []
        return []

    def _run_worker_inner(
        self,
        file_path: Path,
        options: dict,
    ) -> dict[str, bool | str]:
        """Inner processing logic for the file worker.

        Args:
            file_path: Path to the JSON file to process.
            options: Command options.

        Returns:
            Dict with success status and optional broken_dir path.
        """
        raw_text: str = file_path.read_text(encoding="utf-8", errors="ignore")

        # Repair potentially broken JSON with multiple fallback strategies
        fixed_json_str: str = repair_partially_broken_json(raw_text)
        parsed_json: (
            JSONReturnType | tuple[JSONReturnType, list[dict[str, str]]] | str
        ) = json.loads(fixed_json_str)
        operation_name: str | None = extract_operation_name_from_parsed(parsed_json)

        # Check for error-only responses first
        error_description: str | None = detect_error_only_response(parsed_json)
        if error_description:
            if not options.get("skip_broken_moves"):
                broken_dir: Path | None = move_file_to_broken_subdir(
                    file_path,
                    error_description,
                    operation_name=operation_name,
                )
                return {
                    "success": False,
                    "broken_dir": str(broken_dir),
                    "reason": error_description,
                }
            return {
                "success": False,
                "broken_dir": "(skipped)",
                "reason": error_description,
            }

        matched: str | None = detect_non_campaign_keyword(raw_text)
        if matched:
            if not options.get("skip_broken_moves"):
                broken_dir: Path | None = move_file_to_broken_subdir(
                    file_path,
                    matched,
                    operation_name=operation_name,
                )
                return {
                    "success": False,
                    "broken_dir": str(broken_dir),
                    "reason": f"matched '{matched}'",
                }
            return {
                "success": False,
                "broken_dir": "(skipped)",
                "reason": f"matched '{matched}'",
            }
        if "dropCampaign" not in raw_text:
            if not options.get("skip_broken_moves"):
                broken_dir: Path | None = move_file_to_broken_subdir(
                    file_path,
                    "no_dropCampaign",
                    operation_name=operation_name,
                )
                return {
                    "success": False,
                    "broken_dir": str(broken_dir),
                    "reason": "no dropCampaign present",
                }
            return {
                "success": False,
                "broken_dir": "(skipped)",
                "reason": "no dropCampaign present",
            }

        # Normalize and filter to dict responses only
        responses: list[dict[str, Any]] = self._normalize_responses(parsed_json)
        source_timestamp = parse_filename_timestamp(file_path)
        with pghistory.context(
            command="better_import_drops",
            data_source="TwitchDropsMiner",
            source_file=str(file_path),
            source_timestamp=(
                source_timestamp.isoformat() if source_timestamp is not None else ""
            ),
            operation_name=operation_name,
        ) as history_context:
            processed, broken_dir = self.process_responses(
                responses=responses,
                file_path=file_path,
                options=options,
            )
            if source_timestamp is not None:
                backdate_context_events(history_context, source_timestamp)

        if not processed:
            # File was already moved to broken during validation
            return {
                "success": False,
                "broken_dir": str(broken_dir) if broken_dir else "(unknown)",
                "reason": "validation failed",
            }

        campaign_structure: str | None = self._detect_campaign_structure(
            responses[0] if responses else {},
        )
        if not options.get("skip_completed_moves"):
            move_completed_file(
                file_path=file_path,
                operation_name=operation_name,
                campaign_structure=campaign_structure,
            )
        return {"success": True}

    def process_file_worker(
        self,
        file_path: Path,
        options: dict,
    ) -> dict[str, bool | str]:
        """Worker function for processing files.

        Args:
            file_path: Path to the JSON file to process
            options: Command options

        Returns:
            Dict with success status and optional broken_dir path

        Raises:
            ValidationError: If the JSON file fails validation
            json.JSONDecodeError: If the JSON file cannot be parsed
        """
        try:
            return self._run_worker_inner(file_path, options)
        except ValidationError, json.JSONDecodeError:
            if options["crash_on_error"]:
                raise

            if not options.get("skip_broken_moves"):
                parsed_json_local: Any | None = locals().get("parsed_json")
                op_name: str | None = (
                    extract_operation_name_from_parsed(parsed_json_local)
                    if isinstance(parsed_json_local, (dict, list))
                    else None
                )
                broken_dir = move_failed_validation_file(
                    file_path,
                    operation_name=op_name,
                )
                return {"success": False, "broken_dir": str(broken_dir)}
            return {"success": False, "broken_dir": "(skipped)"}

    def _run_file_processing_inner(
        self,
        file_path: Path,
        options: dict,
        progress_bar: tqdm,
    ) -> None:
        """Inner file processing logic with progress reporting.

        Args:
            file_path: Path to the JSON file.
            options: Command options.
            progress_bar: tqdm progress bar instance.
        """
        raw_text: str = file_path.read_text(encoding="utf-8", errors="ignore")

        # Repair potentially broken JSON with multiple fallback strategies
        fixed_json_str: str = repair_partially_broken_json(raw_text)
        parsed_json: (
            JSONReturnType | tuple[JSONReturnType, list[dict[str, str]]] | str
        ) = json.loads(fixed_json_str)
        operation_name: str | None = extract_operation_name_from_parsed(
            parsed_json,
        )

        # Check for error-only responses first
        error_description: str | None = detect_error_only_response(parsed_json)
        if error_description:
            if not options.get("skip_broken_moves"):
                broken_dir: Path | None = move_file_to_broken_subdir(
                    file_path,
                    error_description,
                    operation_name=operation_name,
                )
                progress_bar.write(
                    f"{Fore.RED}✗{Style.RESET_ALL} {file_path.name} → "
                    f"{broken_dir}/{file_path.name} "
                    f"({error_description})",
                )
            else:
                progress_bar.write(
                    f"{Fore.RED}✗{Style.RESET_ALL} {file_path.name} ({error_description}, move skipped)",
                )
            return

        matched: str | None = detect_non_campaign_keyword(raw_text)
        if matched:
            if not options.get("skip_broken_moves"):
                broken_dir: Path | None = move_file_to_broken_subdir(
                    file_path,
                    matched,
                    operation_name=operation_name,
                )
                progress_bar.write(
                    f"{Fore.RED}✗{Style.RESET_ALL} {file_path.name} → "
                    f"{broken_dir}/{file_path.name} "
                    f"(matched '{matched}')",
                )
            else:
                progress_bar.write(
                    f"{Fore.RED}✗{Style.RESET_ALL} {file_path.name} (matched '{matched}', move skipped)",
                )
            return

        if "dropCampaign" not in raw_text:
            if not options.get("skip_broken_moves"):
                broken_dir = move_file_to_broken_subdir(
                    file_path,
                    "no_dropCampaign",
                    operation_name=operation_name,
                )
                progress_bar.write(
                    f"{Fore.RED}✗{Style.RESET_ALL} {file_path.name} → "
                    f"{broken_dir}/{file_path.name} "
                    f"(no dropCampaign present)",
                )
            else:
                progress_bar.write(
                    f"{Fore.RED}✗{Style.RESET_ALL} {file_path.name} (no dropCampaign present, move skipped)",
                )
            return

        # Normalize and filter to dict responses only
        responses: list[dict[str, Any]] = self._normalize_responses(parsed_json)

        source_timestamp = parse_filename_timestamp(file_path)
        with pghistory.context(
            command="better_import_drops",
            data_source="TwitchDropsMiner",
            source_file=str(file_path),
            source_timestamp=(
                source_timestamp.isoformat() if source_timestamp is not None else ""
            ),
            operation_name=operation_name,
        ) as history_context:
            processed, broken_dir = self.process_responses(
                responses=responses,
                file_path=file_path,
                options=options,
            )
            if source_timestamp is not None:
                backdate_context_events(history_context, source_timestamp)

        if not processed:
            # File already moved during validation; nothing more to do here.
            progress_bar.write(
                f"{Fore.RED}✗{Style.RESET_ALL} {file_path.name} → "
                f"{broken_dir}/{file_path.name} (validation failed)",
            )
            return

        campaign_structure: str | None = self._detect_campaign_structure(
            responses[0] if responses else {},
        )
        if not options.get("skip_completed_moves"):
            move_completed_file(
                file_path=file_path,
                operation_name=operation_name,
                campaign_structure=campaign_structure,
            )

        progress_bar.update(1)
        progress_bar.write(f"{Fore.GREEN}✓{Style.RESET_ALL} {file_path.name}")

    def process_file(self, file_path: Path, options: dict) -> None:
        """Reads a JSON file and processes the campaign data.

        Args:
            file_path: Path to the JSON file
            options: Command options

        Raises:
            ValidationError: If the JSON file fails validation
            json.JSONDecodeError: If the JSON file cannot be parsed
        """
        with tqdm(
            total=1,
            desc=f"Processing {file_path.name}",
            unit="file",
            colour="green",
            dynamic_ncols=True,
        ) as progress_bar:
            try:
                self._run_file_processing_inner(file_path, options, progress_bar)
            except ValidationError, json.JSONDecodeError:
                if options.get("crash_on_error"):
                    raise

                if not options.get("skip_broken_moves"):
                    parsed_json_local: Any | None = locals().get("parsed_json")
                    op_name: str | None = (
                        extract_operation_name_from_parsed(parsed_json_local)
                        if isinstance(parsed_json_local, (dict, list))
                        else None
                    )
                    broken_dir = move_failed_validation_file(
                        file_path,
                        operation_name=op_name,
                    )
                    progress_bar.write(
                        f"{Fore.RED}✗{Style.RESET_ALL} {file_path.name} → {broken_dir}/{file_path.name}",
                    )
                else:
                    progress_bar.write(
                        f"{Fore.RED}✗{Style.RESET_ALL} {file_path.name} (move skipped)",
                    )
