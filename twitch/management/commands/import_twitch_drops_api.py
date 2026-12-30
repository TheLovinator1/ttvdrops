"""Import drop, reward, and badge data from the SunkwiBOT/twitch-drops-api repo.

This command fetches ``drops.json``, ``rewards.json``, and ``badges.json`` from the
`SunkwiBOT/twitch-drops-api <https://github.com/SunkwiBOT/twitch-drops-api>`_
GitHub repository and imports the data into the local database.

Usage::

    # Current data (latest commit)
    uv run python manage.py import_twitch_drops_api
    uv run python manage.py import_twitch_drops_api --source "SunkwiBOT/twitch-drops-api"

    # Historical data (all commits, oldest-first - captures expired campaigns)
    uv run python manage.py import_twitch_drops_api --historical
    uv run python manage.py import_twitch_drops_api --historical --max-commits 50
    uv run python manage.py import_twitch_drops_api --historical --git-dir /tmp/mirror

    # Resume historical import from a specific commit (skips older history)
    uv run python manage.py import_twitch_drops_api --merge --historical --start-from 02dabf1

The ``--source`` argument controls the value stored in the
``data_source`` field on imported records (defaults to
``"SunkwiBOT/twitch-drops-api"``).
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import subprocess  # ruff:ignore[suspicious-subprocess-import]
import tempfile
from datetime import UTC
from datetime import datetime
from typing import TYPE_CHECKING
from typing import Any

import httpx
import pghistory
import sentry_sdk
from colorama import Fore
from colorama import Style
from django.core.management.base import BaseCommand
from django.core.management.base import CommandError
from django.utils import timezone
from pydantic import ValidationError

from twitch.history_timestamps import backdate_context_events
from twitch.models import Channel
from twitch.models import ChatBadge
from twitch.models import ChatBadgeSet
from twitch.models import DropBenefit
from twitch.models import DropBenefitEdge
from twitch.models import DropCampaign
from twitch.models import Game
from twitch.models import Organization
from twitch.models import Reward
from twitch.models import RewardCampaign
from twitch.models import RewardCampaignGroup
from twitch.models import TimeBasedDrop
from twitch.schemas import SunkwiBotBadgeSchema
from twitch.schemas import SunkwiBotDropCampaignSchema
from twitch.schemas import SunkwiBotDropGroupSchema
from twitch.schemas import SunkwiBotRewardCampaignSchema
from twitch.schemas import SunkwiBotRewardGroupSchema
from twitch.utils import merge_channel_names
from twitch.utils import normalize_twitch_image_url
from twitch.utils import parse_date
from twitch.utils import prefer_earliest_benefit_snapshot

if TYPE_CHECKING:
    from django.core.management.base import CommandParser
    from django.db.models import Model

    from core.types import ModelFieldValue
    from twitch.schemas import SunkwiBotBenefitEdgeSchema
    from twitch.schemas import SunkwiBotBenefitSchema
    from twitch.schemas import SunkwiBotDropCampaignACLSchema
    from twitch.schemas import SunkwiBotIndividualRewardSchema
    from twitch.schemas import SunkwiBotRewardSchema
    from twitch.schemas import SunkwiBotTimeBasedDropSchema


class Command(BaseCommand):
    """Import drops, rewards, and badges from the SunkwiBOT twitch-drops-api repo."""

    help = (
        "Import drops, rewards, and badges from "
        "SunkwiBOT/twitch-drops-api (GitHub raw JSON)."
    )
    requires_migrations_checks = True

    def add_arguments(self, parser: CommandParser) -> None:
        """Populate the command with arguments."""
        default_drops_url = "https://raw.githubusercontent.com/SunkwiBOT/twitch-drops-api/main/drops.json"
        default_rewards_url = "https://raw.githubusercontent.com/SunkwiBOT/twitch-drops-api/main/rewards.json"
        default_badges_url = "https://raw.githubusercontent.com/SunkwiBOT/twitch-drops-api/main/badges.json"
        parser.add_argument(
            "--source",
            type=str,
            default="SunkwiBOT/twitch-drops-api",
            help=(
                "Value to store in the data_source field. "
                "Default: SunkwiBOT/twitch-drops-api"
            ),
        )
        parser.add_argument(
            "--drops-url",
            type=str,
            default=default_drops_url,
            help=f"URL to fetch drops.json from. Default: {default_drops_url}",
        )
        parser.add_argument(
            "--rewards-url",
            type=str,
            default=default_rewards_url,
            help=f"URL to fetch rewards.json from. Default: {default_rewards_url}",
        )
        parser.add_argument(
            "--badges-url",
            type=str,
            default=default_badges_url,
            help=f"URL to fetch badges.json from. Default: {default_badges_url}",
        )
        parser.add_argument(
            "--drops-only",
            action="store_true",
            help="Only import drops.json (skip rewards.json and badges.json).",
        )
        parser.add_argument(
            "--rewards-only",
            action="store_true",
            help="Only import rewards.json (skip drops.json and badges.json).",
        )
        parser.add_argument(
            "--badges-only",
            action="store_true",
            help="Only import badges.json (skip drops.json and rewards.json).",
        )
        parser.add_argument(
            "--crash-on-error",
            action="store_true",
            help="Crash on first validation/import error instead of continuing.",
        )
        parser.add_argument(
            "--verbose",
            action="store_true",
            help="Print per-record success messages.",
        )
        parser.add_argument(
            "--report",
            action="store_true",
            help=(
                "Compare SunkwiBOT data against the database without importing. "
                "Prints a summary of what's new, what exists, and field-level "
                "differences for overlapping campaigns."
            ),
        )
        parser.add_argument(
            "--merge",
            action="store_true",
            help=(
                "For existing campaigns, fill in empty/blank fields with "
                "SunkwiBOT data without overwriting populated ones. The "
                "original data_source is preserved."
            ),
        )
        parser.add_argument(
            "--update-existing",
            action="store_true",
            help=(
                "By default, campaigns already in the database are skipped "
                "(existing data_source is preserved). Use this flag to "
                "update existing campaigns with the incoming data instead."
            ),
        )
        parser.add_argument(
            "--historical",
            action="store_true",
            help=(
                "Iterate through all git commits (oldest first) to capture "
                "expired campaigns that are no longer in the latest JSON. "
                "Implies --skip-latest unless --no-skip-latest is given."
            ),
        )
        parser.add_argument(
            "--no-skip-latest",
            action="store_true",
            help="When used with --historical, also process the latest commit.",
        )
        parser.add_argument(
            "--max-commits",
            type=int,
            default=0,
            help="Maximum number of *unique-content* commits to process (0 = all).",
        )
        parser.add_argument(
            "--git-dir",
            type=str,
            default="",
            help=(
                "Path to a local bare clone of the repo. If not set, a temp "
                "clone is created and cleaned up."
            ),
        )
        parser.add_argument(
            "--start-from",
            type=str,
            default="",
            help=(
                "With --historical, skip commits older than this commit and "
                "start importing from it (inclusive). Accepts a full or "
                "abbreviated SHA, e.g. --start-from 02dabf1."
            ),
        )
        parser.add_argument(
            "--from-file",
            type=str,
            default="",
            help=(
                "Path to a pre-extracted JSON file (e.g. drops_merged.json "
                "from tools/extract_historical_drops.py). Import this file "
                "directly instead of fetching from git history or URLs. "
                "Much faster than --historical for repeated imports."
            ),
        )

    def handle(self, *args: Any, **options: Any) -> None:  # ruff:ignore[any-type, unused-method-parameter, too-many-locals, too-many-statements]
        """Main entry point for the command.

        Raises:
            CommandError: If the --from-file path does not exist or is invalid.
        """
        source: str = options["source"]
        verbose: bool = options["verbose"]
        crash_on_error: bool = options["crash_on_error"]
        report_mode: bool = options.get("report", False)
        merge_mode: bool = options.get("merge", False)
        skip_existing: bool = not options.get("update_existing")
        historical: bool = options.get("historical", False)
        start_from: str = options.get("start_from", "") or ""
        if start_from and not historical:
            msg = "--start-from can only be used with --historical."
            raise CommandError(msg)

        # Caches for the duration of the command to avoid redundant DB lookups
        self._org_cache: dict[str, Organization] = {}
        self._game_cache: dict[str, Game] = {}
        self._channel_cache: dict[str, Channel] = {}
        self._benefit_cache: dict[str, DropBenefit] = {}
        self._observation_timestamp: Any = timezone.now()

        # Merge mode: fill empty fields on existing campaigns instead of skipping
        self._merge_mode: bool = merge_mode
        if merge_mode:
            skip_existing = False

        drops_count = 0
        rewards_count = 0
        badges_count = 0
        errors: list[str] = []

        if report_mode:
            self._generate_report(
                drops_url=options["drops_url"],
                rewards_url=options["rewards_url"],
                crash_on_error=crash_on_error,
            )
            return

        from_file: str = options.get("from_file", "") or ""

        if from_file:
            # Import from a pre-extracted merged JSON file (fast path).
            # The file is produced by tools/extract_historical_drops.py.
            from_file_path = pathlib.Path(from_file)
            if not from_file_path.exists():
                msg = f"File not found: {from_file}"
                raise CommandError(msg)

            with from_file_path.open(encoding="utf-8") as f:
                raw_data = json.load(f)

            raw_data = self._extract_json_items(raw_data, source=from_file)

            # Detect file type by content structure (old grouped format or
            # newer flat campaigns with nested drops).
            is_badges = any(
                "setId" in item and "versionId" in item for item in raw_data
            )
            is_drops = not is_badges and any(
                "gameId" in item or "drops" in item for item in raw_data
            )

            if is_badges:
                self.stdout.write(
                    f"Importing badges from {from_file} ({len(raw_data)} badges) …",
                )
                badges_count = self._parse_and_import_badges(
                    raw_data=raw_data,
                    verbose=verbose,
                    crash_on_error=crash_on_error,
                    label=from_file_path.name,
                )
            elif is_drops:
                self.stdout.write(
                    f"Importing drops from {from_file} ({len(raw_data)} groups) …",
                )
                drops_count = self._parse_and_import_drops(
                    raw_data=raw_data,
                    source=source,
                    verbose=verbose,
                    crash_on_error=crash_on_error,
                    label=from_file_path.name,
                    skip_existing=skip_existing,
                )
            else:
                self.stdout.write(
                    f"Importing rewards from {from_file} ({len(raw_data)} campaigns) …",
                )
                rewards_count = self._parse_and_import_rewards(
                    raw_data=raw_data,
                    source=source,
                    verbose=verbose,
                    crash_on_error=crash_on_error,
                    label=from_file_path.name,
                    skip_existing=skip_existing,
                )
        elif historical:
            # Historical mode: clone repo and iterate commits
            historical_result = self._process_historical(
                source=source,
                verbose=verbose,
                crash_on_error=crash_on_error,
                skip_latest=not options["no_skip_latest"],
                max_commits=options["max_commits"],
                skip_existing=skip_existing,
                git_dir=options["git_dir"],
                start_from=options.get("start_from", ""),
                drops_only=options.get("drops_only", False),
                rewards_only=options.get("rewards_only", False),
                badges_only=options.get("badges_only", False),
            )
            if len(historical_result) == 3:
                hist_drops, hist_rewards, hist_errors = historical_result
                hist_badges = 0
            else:
                hist_drops, hist_rewards, hist_badges, hist_errors = historical_result
            drops_count += hist_drops
            rewards_count += hist_rewards
            badges_count += hist_badges
            errors.extend(hist_errors)
        else:
            # Normal mode: fetch latest from URLs
            badges_url: str = options.get("badges_url", "") or ""
            badges_only: bool = options.get("badges_only", False)
            if not options["rewards_only"] and not badges_only and options["drops_url"]:
                try:
                    drops_count += self._import_drops(
                        url=options["drops_url"],
                        source=source,
                        verbose=verbose,
                        crash_on_error=crash_on_error,
                        skip_existing=skip_existing,
                    )
                except Exception as exc:  # ruff:ignore[catch-exception-or-base-exception]
                    msg = f"Failed to import drops.json: {exc}"
                    self.stderr.write(self.style.ERROR(msg))
                    errors.append(msg)

            if not options["drops_only"] and not badges_only and options["rewards_url"]:
                try:
                    rewards_count += self._import_rewards(
                        url=options["rewards_url"],
                        source=source,
                        verbose=verbose,
                        crash_on_error=crash_on_error,
                        skip_existing=skip_existing,
                    )
                except Exception as exc:  # ruff:ignore[catch-exception-or-base-exception]
                    msg = f"Failed to import rewards.json: {exc}"
                    self.stderr.write(self.style.ERROR(msg))
                    errors.append(msg)

            if badges_url and not options["drops_only"] and not options["rewards_only"]:
                try:
                    badges_count += self._import_badges(
                        url=badges_url,
                        source=source,
                        verbose=verbose,
                        crash_on_error=crash_on_error,
                    )
                except Exception as exc:  # ruff:ignore[catch-exception-or-base-exception]
                    msg = f"Failed to import badges.json: {exc}"
                    self.stderr.write(self.style.ERROR(msg))
                    errors.append(msg)

        # Summary
        self.stdout.write("\n" + "=" * 50)
        if historical:
            self.stdout.write(
                self.style.SUCCESS(
                    f"✓ Historical drops imported/updated: {drops_count}",
                ),
            )
            self.stdout.write(
                self.style.SUCCESS(
                    f"✓ Historical rewards imported/updated: {rewards_count}",
                ),
            )
            self.stdout.write(
                self.style.SUCCESS(
                    f"✓ Historical badges imported/updated: {badges_count}",
                ),
            )
        else:
            self.stdout.write(
                self.style.SUCCESS(
                    f"✓ Drop campaigns imported/updated: {drops_count}",
                ),
            )
            self.stdout.write(
                self.style.SUCCESS(
                    f"✓ Reward campaigns imported/updated: {rewards_count}",
                ),
            )
            self.stdout.write(
                self.style.SUCCESS(
                    f"✓ Badges imported/updated: {badges_count}",
                ),
            )
        if errors:
            for err in errors:
                self.stdout.write(self.style.ERROR(f"✗ {err}"))
        self.stdout.write("=" * 50)

    # ------------------------------------------------------------------
    # Historical import via git clone
    # ------------------------------------------------------------------

    def _process_historical(
        self,
        source: str,
        *,
        verbose: bool,
        crash_on_error: bool,
        skip_latest: bool,
        max_commits: int,
        git_dir: str,
        skip_existing: bool = False,
        start_from: str = "",
        drops_only: bool = False,
        rewards_only: bool = False,
        badges_only: bool = False,
    ) -> tuple[int, int, int, list[str]]:
        """Clone the repo and iterate commits oldest-first to import historical data.

        Skips commits whose file content is byte-identical to the previously
        processed commit (deduplicates bot spam).

        Args:
            source: data_source label.
            verbose: Print per-record messages.
            crash_on_error: Raise on first error.
            skip_latest: If True, skip the most recent commit (already imported
                by the non-historical path).
            max_commits: Max unique-content commits to process (0 = all).
            git_dir: Path to existing bare clone, or '' to create a temp one.
            skip_existing: If True, skip campaigns already in the database.
            start_from: If set, skip commits older than this SHA and start
                importing from it (inclusive).
            drops_only: Only import historical drops.json.
            rewards_only: Only import historical rewards.json.
            badges_only: Only import historical badges.json.

        Returns:
            Tuple of (drops_count, rewards_count, badges_count, error_messages).
        """
        own_clone = not git_dir
        if own_clone:
            git_clone_url = "https://github.com/SunkwiBOT/twitch-drops-api.git"
            git_dir_obj = tempfile.mkdtemp(prefix="twitch-drops-api-")
            git_dir = git_dir_obj
            self.stdout.write(f"Cloning {git_clone_url} …")
            self._git(
                git_dir,
                "clone",
                "--filter=blob:none",
                "--bare",
                git_clone_url,
                git_dir,
            )
        else:
            self.stdout.write(f"Using existing clone at {git_dir} …")

        drops_count = 0
        rewards_count = 0
        badges_count = 0
        errors: list[str] = []

        try:  # ruff:ignore[too-many-statements-in-try-clause]
            if not rewards_only and not badges_only:
                drops_count += self._import_historical_file(
                    git_dir=git_dir,
                    file_path="drops.json",
                    source=source,
                    verbose=verbose,
                    crash_on_error=crash_on_error,
                    skip_latest=skip_latest,
                    max_commits=max_commits,
                    skip_existing=skip_existing,
                    start_from=start_from,
                )
            if not drops_only and not badges_only:
                rewards_count += self._import_historical_file(
                    git_dir=git_dir,
                    file_path="rewards.json",
                    source=source,
                    verbose=verbose,
                    crash_on_error=crash_on_error,
                    skip_latest=skip_latest,
                    max_commits=max_commits,
                    skip_existing=skip_existing,
                    start_from=start_from,
                )
            if not drops_only and not rewards_only:
                badges_count += self._import_historical_file(
                    git_dir=git_dir,
                    file_path="badges.json",
                    source=source,
                    verbose=verbose,
                    crash_on_error=crash_on_error,
                    skip_latest=skip_latest,
                    max_commits=max_commits,
                    skip_existing=skip_existing,
                    start_from=start_from,
                )
        except Exception as exc:  # ruff:ignore[catch-exception-or-base-exception]
            errors.append(str(exc))
        finally:
            if own_clone:
                self._rmtree(git_dir)

        return drops_count, rewards_count, badges_count, errors

    def _import_historical_file(  # ruff:ignore[too-many-locals, too-many-statements]
        self,
        git_dir: str,
        file_path: str,
        source: str,
        *,
        verbose: bool,
        crash_on_error: bool,
        skip_latest: bool,
        max_commits: int,
        skip_existing: bool,
        start_from: str = "",
    ) -> int:
        """Import all historical versions of a single file from git history.

        Args:
            git_dir: Path to bare clone.
            file_path: Path within repo (e.g. "drops.json").
            source: data_source label.
            verbose: Print per-record messages.
            crash_on_error: Raise on first error.
            skip_latest: If True, skip the newest commit.
            max_commits: Max unique-content commits (0 = all).
            skip_existing: If True, skip campaigns already in the database.
            start_from: If set, skip commits older than this SHA and start
                importing from it (inclusive).

        Returns:
            Number of campaigns imported/updated.
        """
        label = file_path.replace(".json", "")
        self.stdout.write(f"\nCollecting commits for {file_path} …")

        # Get all commits that touched this file, oldest first
        log_output = self._git(
            git_dir,
            "log",
            "--all",
            "--format=%H %ct",
            "--follow",
            "--reverse",
            "--",
            file_path,
        )
        lines = [ln.strip() for ln in log_output.strip().split("\n") if ln.strip()]
        total = len(lines)
        self.stdout.write(f"  Found {total} total commits for {file_path}")

        if start_from:
            lines = self._filter_from_commit(
                git_dir=git_dir,
                lines=lines,
                file_path=file_path,
                start_from=start_from,
            )

        if skip_latest and total > 0:
            lines = lines[:-1]
            self.stdout.write(f"  Skipping latest commit, processing {len(lines)}")

        if max_commits and len(lines) > max_commits:
            lines = lines[:max_commits]
            self.stdout.write(f"  Limited to {max_commits} commits")

        if not lines:
            self.stdout.write(f"  No commits to process for {file_path}")
            return 0

        total_campaigns = 0
        seen_hashes: set[str] = set()
        processed = 0
        skipped_identical = 0

        for line in lines:
            parts = line.split(None, 1)
            if not parts:
                continue
            sha = parts[0]
            commit_timestamp: datetime | None = None
            if len(parts) > 1:
                try:
                    commit_timestamp = datetime.fromtimestamp(
                        int(parts[1]),
                        tz=UTC,
                    )
                except ValueError:
                    commit_timestamp = None

            # Get file content at this commit
            try:
                content = self._git(
                    git_dir,
                    "show",
                    f"{sha}:{file_path}",
                    check=True,
                )
            except subprocess.CalledProcessError:
                # File didn't exist at this commit yet
                continue

            # Skip if content is byte-identical to last processed
            content_hash = hashlib.sha256(content.encode()).hexdigest()
            if content_hash in seen_hashes:
                skipped_identical += 1
                continue
            seen_hashes.add(content_hash)

            try:
                data = json.loads(content)
                data = self._extract_json_items(data, source=f"{file_path}@{sha[:7]}")
            except json.JSONDecodeError, TypeError:
                if verbose:
                    self.stdout.write(
                        f"{Fore.YELLOW}→{Style.RESET_ALL} {sha[:7]}: "
                        f"invalid JSON, skipping",
                    )
                continue

            short_sha = sha[:7]
            self.stdout.write(
                f"  [{processed + 1}/{len(lines)}] Importing {label} @ {short_sha} …",
            )

            previous_timestamp = getattr(
                self,
                "_observation_timestamp",
                timezone.now(),
            )
            with pghistory.context(
                command="import_twitch_drops_api",
                data_source=source,
                label=f"{label}@{short_sha}",
                git_commit=sha,
                source_timestamp=(
                    commit_timestamp.isoformat() if commit_timestamp is not None else ""
                ),
            ) as history_context:
                if commit_timestamp is not None:
                    self._observation_timestamp = commit_timestamp
                try:
                    if file_path == "drops.json":
                        count = self._parse_and_import_drops(
                            raw_data=data,
                            source=source,
                            verbose=verbose,
                            crash_on_error=crash_on_error,
                            label=f"{label}@{short_sha}",
                            skip_existing=skip_existing,
                        )
                    elif file_path == "badges.json":
                        count = self._parse_and_import_badges(
                            raw_data=data,
                            verbose=verbose,
                            crash_on_error=crash_on_error,
                            label=f"{label}@{short_sha}",
                        )
                    else:
                        count = self._parse_and_import_rewards(
                            raw_data=data,
                            source=source,
                            verbose=verbose,
                            crash_on_error=crash_on_error,
                            label=f"{label}@{short_sha}",
                            skip_existing=skip_existing,
                        )
                    if commit_timestamp is not None:
                        backdate_context_events(history_context, commit_timestamp)
                finally:
                    self._observation_timestamp = previous_timestamp

            total_campaigns += count
            processed += 1

        self.stdout.write(
            f"  Done: {processed} versions processed, "
            f"{skipped_identical} skipped (identical content), "
            f"{total_campaigns} total campaigns imported for {file_path}",
        )
        return total_campaigns

    def _filter_from_commit(
        self,
        git_dir: str,
        lines: list[str],
        file_path: str,
        start_from: str,
    ) -> list[str]:
        """Keep only commits at or after ``start_from`` in the commit list.

        The commit is matched by full SHA. If it never touched this file,
        fall back to a timestamp cutoff so the import resumes at the same
        point in time (handles e.g. a drops.json-only commit when importing
        rewards.json).

        Args:
            git_dir: Path to bare clone.
            lines: "SHA timestamp" lines from ``git log --reverse``, oldest first.
            file_path: Path within repo (e.g. "drops.json"), for messages.
            start_from: Full or abbreviated SHA to start from (inclusive).

        Returns:
            The filtered lines, still oldest-first.

        Raises:
            CommandError: If ``start_from`` does not resolve to a commit.
        """
        try:
            full_sha: str = self._git(git_dir, "rev-parse", start_from).strip()
        except subprocess.CalledProcessError:
            msg: str = f"Unknown commit for --start-from: {start_from}"
            raise CommandError(msg) from None

        start_idx: int | None = None
        for i, line in enumerate(lines):
            sha: str = line.split(None, 1)[0]
            if sha == full_sha:
                start_idx = i
                break

        if start_idx is None:
            try:
                start_ct = int(
                    self._git(
                        git_dir,
                        "show",
                        "-s",
                        "--format=%ct",
                        full_sha,
                    ).strip(),
                )
            except subprocess.CalledProcessError:
                msg = f"Unknown commit for --start-from: {start_from}"
                raise CommandError(msg) from None
            for i, line in enumerate(lines):
                _sha, _sep, ct = line.partition(" ")
                if ct and int(ct) >= start_ct:
                    start_idx = i
                    break

        if start_idx is None:
            # Everything for this file is older than the start commit.
            self.stdout.write(f"  No commits at or after {start_from} for {file_path}")
            return []

        skipped: int = start_idx
        kept: list[str] = lines[start_idx:]
        self.stdout.write(
            f"  Starting from commit {start_from} ({skipped} older commits "
            f"skipped, {len(kept)} remaining)",
        )
        return kept

    # ------------------------------------------------------------------
    # Git / filesystem helpers
    # ------------------------------------------------------------------

    def _git(self, git_dir: str, *args: str, check: bool = True) -> str:
        """Run a git command in the bare clone directory.

        Args:
            git_dir: Path to the bare clone.
            *args: Git sub-command and arguments.
            check: If True, raise on non-zero exit.

        Returns:
            Stdout of the git command.
        """
        cmd = ["git", "--git-dir", git_dir, *args]
        result = subprocess.run(cmd, capture_output=True, text=True, check=check)  # ruff:ignore[subprocess-without-shell-equals-true]
        return result.stdout

    def _rmtree(self, path: str) -> None:
        """Recursively remove a directory tree.

        Args:
            path: Path to remove.
        """
        try:
            for root_str, dirs, files in os.walk(path, topdown=False):
                root_path = pathlib.Path(root_str)
                for name in files:
                    (root_path / name).unlink()
                for name in dirs:
                    (root_path / name).rmdir()
            pathlib.Path(path).rmdir()
        except OSError:
            pass

    # ------------------------------------------------------------------
    # drops.json import
    # ------------------------------------------------------------------
    def _fetch_json(self, url: str, label: str) -> list[dict[str, Any]]:
        """Fetch a JSON file from a URL and return its item array.

        Supports both the original top-level array format and the newer
        object format that wraps the items under a key, such as
        ``{"games": [...]}`` for drops and ``{"campaigns": [...]}`` for
        rewards.

        Args:
            url: The URL to fetch.
            label: Human-readable label for error messages.

        Returns:
            Parsed JSON data as a list of dicts.
        """
        http_timeout = 60
        self.stdout.write(f"Fetching {label} from {url} …")
        with httpx.Client(timeout=http_timeout, follow_redirects=True) as client:
            response = client.get(url)
            response.raise_for_status()
        data: Any = response.json()
        return self._extract_json_items(data, source=url)

    @staticmethod
    def _extract_json_items(
        data: Any,  # ruff:ignore[any-type]
        *,
        source: str,
    ) -> list[dict[str, Any]]:
        """Return the item array from an old-style or new-style JSON file.

        The old files are bare arrays. The new files wrap the same arrays in
        an object: drops.json uses ``games`` and rewards.json uses
        ``campaigns``.

        Args:
            data: Parsed JSON data.
            source: URL or filename for error messages.

        Returns:
            The list of item dictionaries.

        Raises:
            TypeError: If ``data`` is neither a list nor an object containing
                a known item array.
        """
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            if isinstance(data.get("badges"), list):
                return [
                    *data["badges"],
                    *(data.get("upcoming") or []),
                ]
            for key in ("games", "campaigns", "drops", "rewards", "items", "data"):
                items = data.get(key)
                if isinstance(items, list):
                    return items
        msg = (
            "Expected a JSON array, or an object containing a 'games', "
            f"'campaigns', or 'badges' array, in {source}; got {type(data).__name__}"
        )
        raise TypeError(msg)

    def _import_drops(
        self,
        url: str,
        source: str,
        *,
        verbose: bool,
        crash_on_error: bool,
        skip_existing: bool = False,
    ) -> int:
        """Import drop campaigns from a drops.json URL.

        Args:
            url: Raw GitHub URL for drops.json.
            source: Data source label to store on records.
            verbose: Print per-record messages.
            crash_on_error: Raise on first error instead of continuing.
            skip_existing: If True, skip campaigns already in the database.

        Returns:
            Number of drop campaigns imported/updated.
        """
        raw_data = self._fetch_json(url, "drops.json")
        with pghistory.context(
            command="import_twitch_drops_api",
            data_source=source,
            label="drops.json",
        ):
            return self._parse_and_import_drops(
                raw_data=raw_data,
                source=source,
                verbose=verbose,
                crash_on_error=crash_on_error,
                label="drops.json",
                skip_existing=skip_existing,
            )

    @staticmethod
    def _strip_typename(data: Any) -> Any:  # ruff:ignore[any-type]
        """Recursively remove ``__typename`` keys from parsed JSON data.

        Old commits in the repo included GraphQL ``__typename`` metadata which
        the SunkwiBot schemas reject with ``extra="forbid"``.  Stripping them
        before validation keeps the schemas strict while still accepting
        historical payloads.

        Args:
            data: Raw parsed JSON (dict, list, or scalar).

        Returns:
            Data with all ``__typename`` keys removed.
        """
        if isinstance(data, dict):
            return {
                k: Command._strip_typename(v)
                for k, v in data.items()
                if k != "__typename"
            }
        if isinstance(data, list):
            return [Command._strip_typename(item) for item in data]
        return data

    def _generate_report(  # ruff:ignore[too-many-locals, too-many-statements]
        self,
        drops_url: str,
        rewards_url: str,
        *,
        crash_on_error: bool,
    ) -> None:
        """Compare SunkwiBOT data against the database without importing.

        Fetches drops.json and rewards.json, validates with schemas, then
        compares against the database to show:
        - How many campaigns are new
        - How many already exist
        - Field-level differences for overlapping campaigns
        - Total counts per source

        Args:
            drops_url: URL for drops.json.
            rewards_url: URL for rewards.json.
            crash_on_error: Raise on first error instead of continuing.

        Raises:
            ValidationError: If any item fails schema validation and crash_on_error is True.
        """
        from collections import Counter  # ruff:ignore[import-outside-top-level]

        self.stdout.write("=" * 60)
        self.stdout.write(self.style.SUCCESS("COMPARISON REPORT"))
        self.stdout.write(
            "Comparing SunkwiBOT data against local database…",
        )
        self.stdout.write("=" * 60)

        # Track differences for field-level comparison
        sample_limit = 5

        for label, raw_url, model_cls, id_field in [  # ruff:ignore[too-many-nested-blocks]
            ("drops", drops_url, DropCampaign, "twitch_id"),
            ("rewards", rewards_url, RewardCampaign, "twitch_id"),
        ]:
            self.stdout.write(f"\n--- {label.upper()} ---")
            try:
                raw_data = self._fetch_json(raw_url, f"{label}.json")
            except Exception as exc:  # ruff:ignore[catch-exception-or-base-exception]
                self.stderr.write(
                    self.style.ERROR(f"  Failed to fetch {label}.json: {exc}"),
                )
                continue

            # Validate
            validated_ids: set[str] = set()
            validated: list[Any] = []
            groups: list[SunkwiBotDropGroupSchema] = []
            if label == "drops":
                for i, raw_item in enumerate(raw_data):
                    try:
                        stripped_item = self._strip_typename(raw_item)
                        groups.append(
                            self._normalize_drop_group(stripped_item),
                        )
                    except ValidationError as exc:
                        if crash_on_error:
                            raise
                        sentry_sdk.capture_exception(exc)
                        self.stdout.write(
                            f"  {Fore.YELLOW}⚠{Style.RESET_ALL} "
                            f"item [{i}] failed validation, skipping",
                        )
                for group in groups:
                    validated_ids.update(reward.twitch_id for reward in group.rewards)
            else:
                for i, raw_item in enumerate(raw_data):
                    try:
                        stripped_item = self._strip_typename(raw_item)
                        validated.append(
                            SunkwiBotRewardCampaignSchema.model_validate(stripped_item),
                        )
                    except ValidationError as exc:
                        if crash_on_error:
                            raise
                        sentry_sdk.capture_exception(exc)
                        self.stdout.write(
                            f"  {Fore.YELLOW}⚠{Style.RESET_ALL} "
                            f"item [{i}] failed validation, skipping",
                        )
                validated_ids.update(c.twitch_id for c in validated)

            # Compare against DB
            existing_ids: set[str] = set(
                model_cls.objects.values_list(id_field, flat=True),
            )
            new_ids = validated_ids - existing_ids
            overlap_ids = validated_ids & existing_ids

            self.stdout.write(
                f"  Total in SunkwiBOT data:    {len(validated_ids)}",
            )
            self.stdout.write(
                f"  Total in local database:    {len(existing_ids)}",
            )
            self.stdout.write(
                f"  New (SunkwiBOT only):       {len(new_ids)}",
            )
            self.stdout.write(
                f"  Overlap (both):             {len(overlap_ids)}",
            )

            # Field-level comparison for overlapping campaigns
            if overlap_ids and label == "drops":
                field_diffs: list[tuple[str, str, str]] = []
                fields_to_check = [
                    "name",
                    "description",
                    "image_url",
                    "start_at",
                    "end_at",
                ]
                for group in groups:
                    for reward in group.rewards:
                        if reward.twitch_id not in overlap_ids:
                            continue
                        try:
                            db_obj = DropCampaign.objects.get(
                                twitch_id=reward.twitch_id,
                            )
                        except DropCampaign.DoesNotExist:
                            continue
                        for field in fields_to_check:
                            ours = getattr(db_obj, field, None)
                            theirs = getattr(reward, field, None)
                            # Compare string forms for dates
                            str_ours = str(ours) if ours is not None else ""
                            str_theirs = str(theirs) if theirs is not None else ""
                            if str_ours.strip() != str_theirs.strip():
                                field_diffs.append(
                                    (field, str_ours, str_theirs),
                                )

                if field_diffs:
                    diff_counter: Counter = Counter()
                    for diff_field, _ours_val, _theirs_val in field_diffs:
                        diff_counter[diff_field] += 1
                    self.stdout.write(
                        "\n  Field differences (overlapping campaigns):",
                    )
                    for field, count in diff_counter.most_common():
                        ours_empty = sum(
                            1 for f, o, _ in field_diffs if f == field and not o.strip()
                        )
                        theirs_empty = sum(
                            1
                            for f, _o, t in field_diffs
                            if f == field and not t.strip()
                        )
                        self.stdout.write(
                            f"    {field}: {count} campaigns differ "
                            f"(we have empty: {ours_empty}, "
                            f"they have empty: {theirs_empty})",
                        )
                    self.stdout.write(
                        "  Use --merge to fill empty fields from SunkwiBOT data.",
                    )
                else:
                    self.stdout.write(
                        "  ✓ No field differences in overlapping campaigns.",
                    )

            elif overlap_ids and label == "rewards":
                fields_to_check = [
                    "name",
                    "brand",
                    "summary",
                    "status",
                ]
                reward_diffs = 0
                for c_id in overlap_ids:
                    try:
                        db_obj = RewardCampaign.objects.get(twitch_id=c_id)
                    except RewardCampaign.DoesNotExist:
                        continue
                    # Re-find the schema entry
                    for c_entry in validated:
                        if c_entry.twitch_id == c_id:
                            for field in fields_to_check:
                                ours = getattr(db_obj, field, None)
                                theirs = getattr(c_entry, field, None)
                                if str(ours or "") != str(theirs or ""):
                                    reward_diffs += 1
                            break
                if reward_diffs:
                    self.stdout.write(
                        f"  {reward_diffs} field differences found in "
                        f"overlapping reward campaigns.",
                    )
                else:
                    self.stdout.write(
                        "  ✓ No field differences in overlapping reward campaigns.",
                    )

            if new_ids:
                self.stdout.write(
                    f"\n  {Fore.GREEN}Sample new campaigns:{Style.RESET_ALL}",
                )
                sample_new = list(new_ids)[:5]
                for sid in sample_new:
                    self.stdout.write(f"    - {sid}")
                if len(new_ids) > sample_limit:
                    self.stdout.write(
                        f"    … and {len(new_ids) - sample_limit} more",
                    )

        self.stdout.write("\n" + "=" * 60)

    def _parse_and_import_drops(
        self,
        raw_data: list[dict[str, Any]],
        source: str,
        *,
        verbose: bool,
        crash_on_error: bool,
        label: str = "drops.json",
        skip_existing: bool = False,
    ) -> int:
        """Validate and import raw drops.json data (from URL or git history).

        Args:
            raw_data: Parsed drops.json array.
            source: Data source label.
            verbose: Print per-record messages.
            crash_on_error: Raise on first error.
            label: Human label for error messages (e.g. "drops.json@abc1234").
            skip_existing: If True, skip campaigns already in the database.

        Returns:
            Number of drop campaigns imported/updated.

        Raises:
            ValidationError: If crash_on_error is True and validation fails.
        """
        raw_data = self._strip_typename(raw_data)
        drop_groups: list[SunkwiBotDropGroupSchema] = []
        for i, item in enumerate(raw_data):
            try:
                group = self._normalize_drop_group(item)
                drop_groups.append(group)
            except ValidationError as e:
                msg = f"{label} item [{i}] failed validation: {e}"
                if crash_on_error:
                    raise
                sentry_sdk.capture_exception(e)
                self.stderr.write(self.style.ERROR(msg))
                continue

        total_campaigns = 0
        for group in drop_groups:
            # Get or create the shared Game for this group
            # Use the first reward's owner as the game's organization
            first_owner = group.rewards[0].owner if group.rewards else None
            org_obj = None
            if first_owner:
                org_obj = self._get_or_create_organization(
                    twitch_id=first_owner.twitch_id,
                    name=first_owner.name,
                    verbose=verbose,
                )

            game_obj = self._get_or_create_game(
                twitch_id=group.game_id,
                display_name=group.game_display_name,
                box_art_url=group.game_box_art_url,
                source=source,
                verbose=verbose,
                org_obj=org_obj,
            )

            for reward in group.rewards:
                try:
                    self._process_sunkwibot_reward(
                        reward=reward,
                        game_obj=game_obj,
                        source=source,
                        verbose=verbose,
                        skip_existing=skip_existing,
                    )
                    total_campaigns += 1
                except Exception as exc:
                    msg = (
                        f"Failed to import reward {reward.twitch_id} "
                        f"({reward.name}): {exc}"
                    )
                    if crash_on_error:
                        raise
                    self.stderr.write(self.style.ERROR(msg))

        return total_campaigns

    @staticmethod
    def _normalize_drop_group(item: dict[str, Any]) -> SunkwiBotDropGroupSchema:
        """Validate an old grouped or newer flat drops.json item as a group.

        Args:
            item: A single top-level item from drops.json.

        Returns:
            A ``SunkwiBotDropGroupSchema`` compatible with the importer.
        """
        if "gameId" in item and "rewards" in item:
            return SunkwiBotDropGroupSchema.model_validate(item)

        campaign = SunkwiBotDropCampaignSchema.model_validate(item)
        return Command._drop_campaign_to_group(campaign)

    @staticmethod
    def _drop_campaign_to_group(
        campaign: SunkwiBotDropCampaignSchema,
    ) -> SunkwiBotDropGroupSchema:
        """Convert a newer flat drops.json campaign to the legacy group shape.

        Args:
            campaign: Validated flat drop campaign.

        Returns:
            A ``SunkwiBotDropGroupSchema`` wrapping the campaign as its reward.
        """
        game = campaign.game
        time_based_drops: list[dict[str, Any]] = []
        for drop in campaign.drops:
            benefit_edges: list[dict[str, Any]] = []
            for reward in drop.rewards:
                benefit: dict[str, Any] = {
                    "id": reward.twitch_id,
                    "entitlementLimit": reward.claim_limit,
                    "game": (
                        {
                            "id": reward.game.twitch_id,
                            "name": reward.game.name,
                        }
                        if reward.game
                        else None
                    ),
                    "imageAssetURL": reward.image_url,
                    "isIosAvailable": reward.is_ios_available,
                    "kind": reward.kind,
                    "name": reward.name,
                    "ownerOrganization": (
                        {
                            "id": reward.owner.twitch_id,
                            "name": reward.owner.name,
                        }
                        if reward.owner
                        else None
                    ),
                    "distributionType": reward.distribution_type
                    or {
                        "BADGE": "BADGE",
                        "IN_GAME_ITEM": "DIRECT_ENTITLEMENT",
                    }.get(reward.kind or "", ""),
                }
                benefit_edges.append({
                    "benefit": benefit,
                    "entitlementLimit": reward.claim_limit,
                })
            time_based_drops.append({
                "id": drop.twitch_id,
                "name": drop.name,
                "requiredSubs": drop.required_subs,
                "benefitEdges": benefit_edges,
                "endAt": drop.end_at,
                "eventTriggered": drop.event_triggered,
                "preconditionDrops": None,
                "repeat": drop.repeat,
                "requiredMinutesWatched": drop.required_minutes,
                "requiresDropIds": drop.requires_drop_ids,
                "startAt": drop.start_at,
            })

        allow: dict[str, Any] | None = None
        if campaign.channels is not None:
            allow = {
                "channels": [
                    {
                        "id": channel.twitch_id,
                        "displayName": channel.display_name,
                        "name": channel.name,
                    }
                    for channel in campaign.channels.allowed
                ],
                # Older snapshots set isEnabled exactly when the campaign had
                # a non-empty restricted channel list.
                "isEnabled": campaign.channels.is_restricted,
            }

        return SunkwiBotDropGroupSchema.model_validate({
            "endAt": campaign.end_at,
            "gameBoxArtURL": game.box_art_url or "",
            "gameDisplayName": game.name,
            "gameId": game.twitch_id,
            "rewards": [
                {
                    "id": campaign.twitch_id,
                    "allow": allow,
                    "accountLinkURL": campaign.account_link_url,
                    "changedAt": campaign.changed_at,
                    "description": campaign.description,
                    "detailsURL": campaign.details_url,
                    "endAt": campaign.end_at,
                    "eventBasedDrops": [],
                    "firstSeenAt": campaign.first_seen_at,
                    "game": {
                        "id": game.twitch_id,
                        "slug": game.slug or "",
                        "displayName": game.name,
                    },
                    "imageURL": campaign.image_url,
                    "name": campaign.name,
                    "owner": (
                        {
                            "id": campaign.owner.twitch_id,
                            "name": campaign.owner.name,
                        }
                        if campaign.owner
                        else None
                    ),
                    "startAt": campaign.start_at,
                    "status": campaign.status,
                    "timeBasedDrops": time_based_drops,
                    "version": campaign.version,
                    "webUrl": campaign.web_url,
                },
            ],
            "startAt": campaign.start_at,
        })

    def _process_sunkwibot_reward(  # ruff:ignore[too-many-statements]
        self,
        reward: SunkwiBotRewardSchema,
        game_obj: Game,
        source: str,
        *,
        verbose: bool,
        skip_existing: bool = False,
    ) -> None:
        """Process a single reward item from drops.json into a DropCampaign.

        Args:
            reward: The validated reward schema from drops.json.
            game_obj: The Game instance for this campaign.
            source: Data source label.
            verbose: Print per-record messages.
            skip_existing: If True, skip if campaign already exists.
        """
        # Owner organization
        owner_org_obj: Organization | None = None
        if reward.owner:
            owner_org_obj = self._get_or_create_organization(
                twitch_id=reward.owner.twitch_id,
                name=reward.owner.name,
                verbose=verbose,
            )

        if reward.game and reward.game.slug:
            slug_updates = self._drop_empty_updates(
                game_obj,
                {"slug": reward.game.slug},
                ("slug",),
            )
            if getattr(self, "_merge_mode", False):
                slug_updates = self._fill_empty_updates(game_obj, slug_updates)
            self._save_if_changed(game_obj, slug_updates)

        # Parse dates
        start_at_dt = parse_date(reward.start_at)
        end_at_dt = parse_date(reward.end_at)

        changed_at_dt = parse_date(reward.changed_at) if reward.changed_at else None
        first_seen_at_dt = (
            parse_date(reward.first_seen_at) if reward.first_seen_at else None
        )
        defaults: dict[str, Any] = {
            "name": reward.name,
            "description": reward.description,
            "image_url": normalize_twitch_image_url(reward.image_url),
            "game": game_obj,
            "start_at": start_at_dt,
            "end_at": end_at_dt,
            "details_url": reward.details_url,
            "account_link_url": reward.account_link_url,
            "api_status": reward.status,
            "event_based_drops": reward.event_based_drops or [],
            "changed_at": changed_at_dt,
            "first_seen_at": first_seen_at_dt,
            "version": reward.version,
            "web_url": reward.web_url or "",
            "last_seen_at": self._get_observation_timestamp(),
            "data_source": source,
        }
        if owner_org_obj is not None:
            defaults["owner"] = owner_org_obj

        existing: DropCampaign | None = DropCampaign.objects.filter(
            twitch_id=reward.twitch_id,
        ).first()
        if (
            existing is not None
            and existing.last_seen_at is not None
            and existing.last_seen_at > self._get_observation_timestamp()
        ):
            return

        # Merge mode: fill empty fields, never overwrite populated ones
        if existing is not None and getattr(self, "_merge_mode", False):
            changed = False
            merge_fields: dict[str, ModelFieldValue] = {
                "description": reward.description,
                "image_url": normalize_twitch_image_url(reward.image_url),
                "details_url": reward.details_url,
                "api_status": reward.status,
                "event_based_drops": reward.event_based_drops or [],
                "changed_at": changed_at_dt,
                "first_seen_at": first_seen_at_dt,
                "version": reward.version,
                "web_url": reward.web_url or "",
                "owner": owner_org_obj,
            }
            for field, new_value in merge_fields.items():
                old_value = getattr(existing, field, None)
                if not old_value and new_value:
                    setattr(existing, field, new_value)
                    changed = True
            if changed:
                existing.save(update_fields=list(merge_fields.keys()))
            # Track enrichment
            self._append_operation_name(existing, source)
            if verbose:
                action = "Merged" if changed else "Skipped (merged)"
                self.stdout.write(
                    f"{Fore.CYAN}→{Style.RESET_ALL} {action} campaign: {reward.name}",
                )
            # Still process time-based drops and channels for existing
            if reward.time_based_drops:
                for tbd_schema in reward.time_based_drops:
                    self._process_time_based_drop(
                        tbd_schema=tbd_schema,
                        campaign_obj=existing,
                        source=source,
                        verbose=verbose,
                    )
            if reward.allow:
                self._process_allow_channels(
                    allow_schema=reward.allow,
                    campaign_obj=existing,
                    verbose=verbose,
                    merge_existing=True,
                )
            if not existing.is_fully_imported:
                existing.is_fully_imported = True
                existing.save(update_fields=["is_fully_imported"])
            return

        if skip_existing and existing is not None:
            if verbose:
                self.stdout.write(
                    f"{Fore.YELLOW}→{Style.RESET_ALL} Skipped campaign: "
                    f"{reward.name} (already exists)",
                )
            self._append_operation_name(existing, source)
            # Still accumulate channels and time-based drops for skipped
            # campaigns so historical channels are never lost.
            if reward.time_based_drops:
                for tbd_schema in reward.time_based_drops:
                    self._process_time_based_drop(
                        tbd_schema=tbd_schema,
                        campaign_obj=existing,
                        source=source,
                        verbose=verbose,
                    )
            if reward.allow:
                self._process_allow_channels(
                    allow_schema=reward.allow,
                    campaign_obj=existing,
                    verbose=verbose,
                )
            if not existing.is_fully_imported:
                existing.is_fully_imported = True
                existing.save(update_fields=["is_fully_imported"])
            return

        campaign_obj, created = DropCampaign.objects.get_or_create(
            twitch_id=reward.twitch_id,
            defaults=defaults,
        )
        if not created:
            self._save_campaign_if_changed(campaign_obj, defaults)
        self._append_operation_name(campaign_obj, source)

        if verbose:
            action = "Created" if created else "Updated"
            self.stdout.write(
                f"{Fore.GREEN}✓{Style.RESET_ALL} {action} campaign: "
                f"{reward.name} (source: {source})",
            )

        # Process time-based drops
        if reward.time_based_drops:
            for tbd_schema in reward.time_based_drops:
                self._process_time_based_drop(
                    tbd_schema=tbd_schema,
                    campaign_obj=campaign_obj,
                    source=source,
                    verbose=verbose,
                )

        # Process allowed channels
        if reward.allow:
            self._process_allow_channels(
                allow_schema=reward.allow,
                campaign_obj=campaign_obj,
                verbose=verbose,
            )

        # Mark as fully imported
        if not campaign_obj.is_fully_imported:
            campaign_obj.is_fully_imported = True
            campaign_obj.save(update_fields=["is_fully_imported"])

    def _process_time_based_drop(
        self,
        tbd_schema: SunkwiBotTimeBasedDropSchema,
        campaign_obj: DropCampaign,
        source: str,  # ruff:ignore[unused-method-parameter]
        *,
        verbose: bool,
    ) -> None:
        """Process a single TimeBasedDrop from the SunkwiBOT schema.

        Args:
            tbd_schema: A SunkwiBotTimeBasedDropSchema instance.
            campaign_obj: The parent DropCampaign.
            source: Data source label.
            verbose: Print per-record messages.
        """
        start_at_dt = parse_date(tbd_schema.start_at)
        end_at_dt = parse_date(tbd_schema.end_at)

        drop_defaults: dict[str, Any] = {
            "campaign": campaign_obj,
            "name": tbd_schema.name,
        }
        if tbd_schema.required_subs is not None:
            drop_defaults["required_subs"] = tbd_schema.required_subs
        if tbd_schema.required_minutes_watched is not None:
            drop_defaults["required_minutes_watched"] = (
                tbd_schema.required_minutes_watched
            )
        if tbd_schema.precondition_drops is not None:
            drop_defaults["precondition_drops"] = tbd_schema.precondition_drops
        if tbd_schema.event_triggered is not None:
            drop_defaults["event_triggered"] = tbd_schema.event_triggered
        if tbd_schema.requires_drop_ids:
            drop_defaults["requires_drop_ids"] = tbd_schema.requires_drop_ids
        if tbd_schema.repeat is not None:
            drop_defaults["repeat"] = tbd_schema.repeat
        if start_at_dt is not None:
            drop_defaults["start_at"] = start_at_dt
        if end_at_dt is not None:
            drop_defaults["end_at"] = end_at_dt

        drop_obj, created = TimeBasedDrop.objects.get_or_create(
            twitch_id=tbd_schema.twitch_id,
            defaults=drop_defaults,
        )
        if not created:
            if getattr(self, "_merge_mode", False):
                self._save_if_changed(
                    drop_obj,
                    self._fill_empty_updates(drop_obj, drop_defaults),
                )
            else:
                self._save_time_based_drop_if_changed(drop_obj, drop_defaults)

        if verbose and created:
            self.stdout.write(
                f"{Fore.GREEN}✓{Style.RESET_ALL} Created TimeBasedDrop: "
                f"{tbd_schema.name}",
            )

        # Process benefit edges
        for edge_schema in tbd_schema.benefit_edges:
            self._process_benefit_edge(
                edge_schema=edge_schema,
                drop_obj=drop_obj,
                verbose=verbose,
            )

    def _process_benefit_edge(
        self,
        edge_schema: SunkwiBotBenefitEdgeSchema,
        drop_obj: TimeBasedDrop,
        *,
        verbose: bool,
    ) -> None:
        """Process a benefit edge, creating/updating the benefit and edge.

        Args:
            edge_schema: A SunkwiBotBenefitEdgeSchema instance.
            drop_obj: The parent TimeBasedDrop.
            verbose: Print per-record messages.
        """
        benefit_schema = edge_schema.benefit

        # Get or create benefit
        cache_key = benefit_schema.twitch_id
        cached = self._benefit_cache.get(cache_key)
        if cached is not None:
            benefit_obj = cached
        else:
            benefit_obj = DropBenefit.objects.filter(
                twitch_id=benefit_schema.twitch_id,
            ).first()

        if benefit_obj is None:
            created_at_dt = (
                parse_date(benefit_schema.created_at)
                if benefit_schema.created_at
                else None
            )
            benefit_defaults: dict[str, Any] = {
                "name": benefit_schema.name,
                "image_asset_url": normalize_twitch_image_url(
                    benefit_schema.image_asset_url,
                ),
                "distribution_type": benefit_schema.distribution_type or "",
                "kind": benefit_schema.kind or "",
                "created_at": created_at_dt,
            }
            if benefit_schema.entitlement_limit is not None:
                benefit_defaults["entitlement_limit"] = benefit_schema.entitlement_limit
            if benefit_schema.is_ios_available is not None:
                benefit_defaults["is_ios_available"] = benefit_schema.is_ios_available
            benefit_defaults.update(
                self._benefit_relationship_defaults(
                    benefit_schema=benefit_schema,
                    verbose=verbose,
                ),
            )
            benefit_obj = DropBenefit.objects.create(
                twitch_id=benefit_schema.twitch_id,
                **benefit_defaults,
            )
            if verbose:
                self.stdout.write(
                    f"{Fore.GREEN}✓{Style.RESET_ALL} Created DropBenefit: "
                    f"{benefit_schema.name}",
                )
        else:
            defaults: dict[str, Any] = {
                "name": benefit_schema.name,
                "image_asset_url": normalize_twitch_image_url(
                    benefit_schema.image_asset_url,
                ),
                "distribution_type": benefit_schema.distribution_type or "",
            }
            if benefit_schema.kind is not None:
                defaults["kind"] = benefit_schema.kind
            if benefit_schema.entitlement_limit is not None:
                defaults["entitlement_limit"] = benefit_schema.entitlement_limit
            if benefit_schema.is_ios_available is not None:
                defaults["is_ios_available"] = benefit_schema.is_ios_available
            if benefit_schema.created_at:
                created_at_dt = parse_date(benefit_schema.created_at)
                if created_at_dt:
                    defaults["created_at"] = created_at_dt
            defaults.update(
                self._benefit_relationship_defaults(
                    benefit_schema=benefit_schema,
                    verbose=verbose,
                ),
            )
            if getattr(self, "_merge_mode", False):
                self._save_if_changed(
                    benefit_obj,
                    self._fill_empty_updates(benefit_obj, defaults),
                )
            else:
                self._save_benefit_if_changed(benefit_obj, defaults)

        self._benefit_cache[cache_key] = benefit_obj

        # Create or update the edge
        edge_defaults: dict[str, Any] = {}
        if edge_schema.entitlement_limit is not None:
            edge_defaults["entitlement_limit"] = edge_schema.entitlement_limit
        edge_obj, edge_created = DropBenefitEdge.objects.get_or_create(
            drop=drop_obj,
            benefit=benefit_obj,
            defaults=edge_defaults,
        )
        if not edge_created:
            if getattr(self, "_merge_mode", False):
                edge_defaults = self._fill_empty_updates(edge_obj, edge_defaults)
            self._save_if_changed(edge_obj, edge_defaults)

    def _benefit_relationship_defaults(
        self,
        benefit_schema: SunkwiBotBenefitSchema,
        *,
        verbose: bool,
    ) -> dict[str, Any]:
        """Resolve game and owner relationships for a SunkwiBOT benefit.

        Args:
            benefit_schema: The benefit schema to inspect.
            verbose: Print per-record messages.

        Returns:
            Field defaults for the game and owner organization.
        """
        defaults: dict[str, Any] = {}

        if benefit_schema.game:
            game_id = benefit_schema.game.get("id")
            if isinstance(game_id, str) and game_id:
                game_obj: Game | None = self._game_cache.get(game_id)
                if game_obj is None:
                    game_obj = Game.objects.filter(twitch_id=game_id).first()
                if game_obj is not None:
                    defaults["game"] = game_obj

        if benefit_schema.owner_organization:
            org_id = benefit_schema.owner_organization.get("id")
            org_name = benefit_schema.owner_organization.get("name")
            if isinstance(org_id, str) and isinstance(org_name, str):
                defaults["owner_organization"] = self._get_or_create_organization(
                    twitch_id=org_id,
                    name=org_name,
                    verbose=verbose,
                )

        return defaults

    def _process_allow_channels(
        self,
        allow_schema: SunkwiBotDropCampaignACLSchema,
        campaign_obj: DropCampaign,
        *,
        verbose: bool,
        merge_existing: bool = False,
    ) -> None:
        """Add allow.channels to the campaign without removing existing ones.

        SunkwiBOT's channel lists are incomplete. TwitchDropsMiner is the
        authoritative source and writes the full list, so this importer must be
        additive-only; otherwise every SunkwiBOT refresh removes channels that
        TwitchDropsMiner added and the history flaps.

        Args:
            allow_schema: A SunkwiBotDropCampaignACLSchema instance.
            campaign_obj: The DropCampaign to update.
            verbose: Print per-record messages.
            merge_existing: Preserve allow_is_enabled on existing campaigns.
        """
        # Update allow_is_enabled unless merging into an existing campaign.
        if (
            not merge_existing
            and campaign_obj.allow_is_enabled != allow_schema.is_enabled
        ):
            campaign_obj.allow_is_enabled = allow_schema.is_enabled
            campaign_obj.save(update_fields=["allow_is_enabled"])

        if not allow_schema.channels:
            return

        channel_objects: list[Channel] = []
        for ch in allow_schema.channels:
            incoming_display_name: str = ch.display_name or ch.name
            display_name, display_names = merge_channel_names(
                "",
                None,
                incoming_display_name,
                ch.name,
            )
            channel_obj, created = Channel.objects.get_or_create(
                twitch_id=ch.twitch_id,
                defaults={
                    "name": ch.name,
                    "display_name": display_name,
                    "display_names": display_names,
                },
            )
            if not created:
                display_name, display_names = merge_channel_names(
                    channel_obj.display_name,
                    channel_obj.display_names,
                    incoming_display_name,
                    ch.name,
                )
                self._save_if_changed(
                    channel_obj,
                    {
                        "name": ch.name,
                        "display_name": display_name,
                        "display_names": display_names,
                    },
                )
            if verbose and created:
                self.stdout.write(
                    f"{Fore.GREEN}✓{Style.RESET_ALL} Created channel: {incoming_display_name}",
                )
            channel_objects.append(channel_obj)

        campaign_obj.allow_channels.add(*channel_objects)

    # ------------------------------------------------------------------
    # badges.json import
    # ------------------------------------------------------------------

    def _import_badges(
        self,
        url: str,
        source: str,
        *,
        verbose: bool,
        crash_on_error: bool,
    ) -> int:
        """Import badges from a badges.json URL.

        Args:
            url: Raw GitHub URL for badges.json.
            source: Data source label to store on records.
            verbose: Print per-record messages.
            crash_on_error: Raise on first error instead of continuing.

        Returns:
            Number of badges imported/updated.
        """
        raw_data = self._fetch_json(url, "badges.json")
        with pghistory.context(
            command="import_twitch_drops_api",
            data_source=source,
            label="badges.json",
        ):
            return self._parse_and_import_badges(
                raw_data=raw_data,
                verbose=verbose,
                crash_on_error=crash_on_error,
                label="badges.json",
            )

    def _parse_and_import_badges(
        self,
        raw_data: list[dict[str, Any]],
        *,
        verbose: bool,
        crash_on_error: bool,
        label: str = "badges.json",
    ) -> int:
        """Validate and import raw badges.json data.

        Args:
            raw_data: Parsed badges.json array.
            verbose: Print per-record messages.
            crash_on_error: Raise on first error.
            label: Human label for error messages.

        Returns:
            Number of badges imported/updated.

        Raises:
            ValidationError: If crash_on_error is True and validation fails.
        """
        raw_data = self._strip_typename(raw_data)
        total = 0
        for i, item in enumerate(raw_data):
            try:
                badge = SunkwiBotBadgeSchema.model_validate(item)
            except ValidationError as e:
                msg = f"{label} item [{i}] failed validation: {e}"
                if crash_on_error:
                    raise
                sentry_sdk.capture_exception(e)
                self.stderr.write(self.style.ERROR(msg))
                continue
            try:
                self._process_badge(badge=badge, verbose=verbose)
                total += 1
            except Exception as exc:
                msg = (
                    f"Failed to import badge {badge.set_id}/{badge.version_id} "
                    f"({badge.title}): {exc}"
                )
                if crash_on_error:
                    raise
                sentry_sdk.capture_exception(exc)
                self.stderr.write(self.style.ERROR(msg))
        return total

    def _process_badge(  # ruff:ignore[too-many-statements]
        self,
        badge: SunkwiBotBadgeSchema,
        *,
        verbose: bool,
    ) -> None:
        """Process a single badge from badges.json.

        Args:
            badge: Validated SunkwiBotBadgeSchema.
            verbose: Print per-record messages.
        """
        badge_set_obj, _ = ChatBadgeSet.objects.get_or_create(set_id=badge.set_id)
        requirement = badge.requirement

        defaults: dict[str, Any] = {
            "image_url_1x": normalize_twitch_image_url(badge.image_url_1x),
            "image_url_2x": normalize_twitch_image_url(badge.image_url_2x),
            "image_url_4x": normalize_twitch_image_url(badge.image_url_4x),
            "title": badge.title,
            "description": badge.description,
            "first_seen_at": (
                parse_date(badge.first_seen_at) if badge.first_seen_at else None
            ),
            "changed_at": parse_date(badge.changed_at) if badge.changed_at else None,
            "version": badge.version,
            "web_url": badge.web_url or "",
        }
        if badge.click_action is not None:
            defaults["click_action"] = badge.click_action
        if badge.click_url is not None:
            defaults["click_url"] = badge.click_url

        availability = badge.availability
        if availability is not None:
            defaults.update({
                "availability_cost": availability.cost or "",
                "availability_status": availability.status or "",
                "availability_start_at": (
                    parse_date(availability.start_at) if availability.start_at else None
                ),
                "availability_end_at": (
                    parse_date(availability.end_at) if availability.end_at else None
                ),
                "availability_removed_at": (
                    parse_date(availability.removed_at)
                    if availability.removed_at
                    else None
                ),
                "availability_event_title": (
                    availability.event.title
                    if availability.event is not None and availability.event.title
                    else ""
                ),
                "availability_objectives": availability.objectives or [],
                "availability_evolves_from_set_id": (
                    availability.evolves_from.set_id
                    if availability.evolves_from is not None
                    else ""
                ),
                "availability_evolves_from_version_id": (
                    availability.evolves_from.version_id
                    if availability.evolves_from is not None
                    else ""
                ),
            })
            if availability.rarity is not None:
                defaults["availability_rarity"] = availability.rarity.model_dump(
                    by_alias=True,
                    exclude_none=True,
                )
            if availability.watch is not None:
                if availability.watch.days is not None:
                    defaults["availability_watch_days"] = availability.watch.days
                if availability.watch.minutes is not None:
                    defaults["availability_watch_minutes"] = availability.watch.minutes

        if requirement is not None:
            defaults.update({
                "requirement_campaign_id": requirement.campaign_id or "",
                "requirement_campaign_image_url": (
                    normalize_twitch_image_url(requirement.campaign_image_url)
                    if requirement.campaign_image_url
                    else ""
                ),
                "requirement_campaign_name": requirement.campaign_name or "",
                "requirement_categories": [
                    category.model_dump(by_alias=True, exclude_none=True)
                    for category in requirement.categories
                ],
                "requirement_channels": requirement.channels or [],
                "requirement_evolves_from_set_id": (
                    requirement.evolves_from.set_id
                    if requirement.evolves_from is not None
                    else ""
                ),
                "requirement_evolves_from_version_id": (
                    requirement.evolves_from.version_id
                    if requirement.evolves_from is not None
                    else ""
                ),
                "requirement_game_id": requirement.game_id or "",
                "requirement_game_name": requirement.game_name or "",
                "requirement_source": requirement.source or "",
            })
            if requirement.channel_count is not None:
                defaults["requirement_channel_count"] = requirement.channel_count
            if requirement.collection is not None:
                if requirement.collection.chest_size is not None:
                    defaults["requirement_collection_chest_size"] = (
                        requirement.collection.chest_size
                    )
                if requirement.collection.complete_all is not None:
                    defaults["requirement_collection_complete_all"] = (
                        requirement.collection.complete_all
                    )
            if requirement.start_at:
                defaults["requirement_start_at"] = parse_date(requirement.start_at)
            if requirement.end_at:
                defaults["requirement_end_at"] = parse_date(requirement.end_at)
            if requirement.repeat is not None:
                if requirement.repeat.every_hours is not None:
                    defaults["requirement_repeat_every_hours"] = (
                        requirement.repeat.every_hours
                    )
                if requirement.repeat.times is not None:
                    defaults["requirement_repeat_times"] = requirement.repeat.times
            if requirement.required_minutes is not None:
                defaults["requirement_required_minutes"] = requirement.required_minutes
            if requirement.required_subs is not None:
                defaults["requirement_required_subs"] = requirement.required_subs
            if requirement.watch_time_only is not None:
                defaults["requirement_watch_time_only"] = requirement.watch_time_only

        protected_fields = (
            "image_url_1x",
            "image_url_2x",
            "image_url_4x",
            "title",
            "description",
            "click_action",
            "click_url",
            "web_url",
            "first_seen_at",
            "changed_at",
            "availability_cost",
            "availability_status",
            "availability_start_at",
            "availability_end_at",
            "availability_removed_at",
            "availability_event_title",
            "availability_objectives",
            "availability_rarity",
            "availability_evolves_from_set_id",
            "availability_evolves_from_version_id",
            "requirement_campaign_id",
            "requirement_campaign_image_url",
            "requirement_campaign_name",
            "requirement_categories",
            "requirement_channels",
            "requirement_evolves_from_set_id",
            "requirement_evolves_from_version_id",
            "requirement_game_id",
            "requirement_game_name",
            "requirement_source",
            "requirement_start_at",
            "requirement_end_at",
        )
        badge_obj, created = ChatBadge.objects.get_or_create(
            badge_set=badge_set_obj,
            badge_id=badge.version_id,
            defaults=defaults,
        )
        if not created:
            updates = self._drop_empty_updates(
                badge_obj,
                defaults,
                protected_fields,
            )
            if getattr(self, "_merge_mode", False):
                updates = self._fill_empty_updates(badge_obj, updates)
            self._save_if_changed(badge_obj, updates)
        if verbose:
            action = "Created" if created else "Updated"
            self.stdout.write(
                f"{Fore.GREEN}✓{Style.RESET_ALL} {action} badge: "
                f"{badge.set_id}/{badge.version_id} ({badge.title})",
            )

    # ------------------------------------------------------------------
    # rewards.json import
    # ------------------------------------------------------------------

    def _import_rewards(
        self,
        url: str,
        source: str,
        *,
        verbose: bool,
        crash_on_error: bool,
        skip_existing: bool = False,
    ) -> int:
        """Import reward campaigns from a rewards.json URL.

        Args:
            url: Raw GitHub URL for rewards.json.
            source: Data source label to store on records.
            verbose: Print per-record messages.
            crash_on_error: Raise on first error instead of continuing.
            skip_existing: If True, skip campaigns already in the database.

        Returns:
            Number of reward campaigns imported/updated.
        """
        raw_data = self._fetch_json(url, "rewards.json")
        with pghistory.context(
            command="import_twitch_drops_api",
            data_source=source,
            label="rewards.json",
        ):
            return self._parse_and_import_rewards(
                raw_data=raw_data,
                source=source,
                verbose=verbose,
                crash_on_error=crash_on_error,
                label="rewards.json",
                skip_existing=skip_existing,
            )

    def _parse_and_import_rewards(
        self,
        raw_data: list[dict[str, Any]],
        source: str,
        *,
        verbose: bool,
        crash_on_error: bool,
        label: str = "rewards.json",
        skip_existing: bool = False,
    ) -> int:
        """Validate and import raw rewards.json data (from URL or git history).

        Args:
            raw_data: Parsed rewards.json array.
            source: Data source label.
            verbose: Print per-record messages.
            crash_on_error: Raise on first error.
            label: Human label for error messages.
            skip_existing: If True, skip campaigns already in the database.

        Returns:
            Number of reward campaigns imported/updated.

        Raises:
            ValidationError: If crash_on_error is True and validation fails.
        """
        raw_data = self._strip_typename(raw_data)
        validated: list[SunkwiBotRewardCampaignSchema] = []
        for i, item in enumerate(raw_data):
            try:
                campaign = SunkwiBotRewardCampaignSchema.model_validate(item)
                validated.append(campaign)
            except ValidationError as e:
                msg = f"{label} item [{i}] failed validation: {e}"
                if crash_on_error:
                    raise
                sentry_sdk.capture_exception(e)
                self.stderr.write(self.style.ERROR(msg))
                continue

        total = 0
        for campaign in validated:
            try:
                self._process_reward_campaign(
                    campaign=campaign,
                    source=source,
                    verbose=verbose,
                    skip_existing=skip_existing,
                )
                total += 1
            except Exception as exc:
                msg = (
                    f"Failed to import reward campaign {campaign.twitch_id} "
                    f"({campaign.name}): {exc}"
                )
                if crash_on_error:
                    raise
                self.stderr.write(self.style.ERROR(msg))

        return total

    def _process_reward_campaign(  # ruff:ignore[too-many-locals, too-many-statements]
        self,
        campaign: SunkwiBotRewardCampaignSchema,
        source: str,
        *,
        verbose: bool,
        skip_existing: bool = False,
    ) -> None:
        """Process a single reward campaign from rewards.json.

        Args:
            campaign: Validated reward campaign schema.
            source: Data source label.
            verbose: Print per-record messages.
            skip_existing: If True, skip if campaign already exists.
        """
        starts_at_dt = parse_date(campaign.starts_at)
        ends_at_dt = parse_date(campaign.ends_at)
        changed_at_dt = parse_date(campaign.changed_at) if campaign.changed_at else None
        first_seen_at_dt = (
            parse_date(campaign.first_seen_at) if campaign.first_seen_at else None
        )
        unlock_defaults: dict[str, Any] = {}
        if campaign.unlock_requirements is not None:
            requirement = campaign.unlock_requirements
            if requirement.minute_watched_goal is not None:
                unlock_defaults["unlock_required_minutes"] = (
                    requirement.minute_watched_goal
                )
            if requirement.subs_goal is not None:
                unlock_defaults["unlock_required_subs"] = requirement.subs_goal
            if requirement.event_trigger_goal is not None:
                unlock_defaults["unlock_required_events"] = (
                    requirement.event_trigger_goal
                )
            if requirement.turbo_subs_goal is not None:
                unlock_defaults["unlock_required_turbo_subs"] = (
                    requirement.turbo_subs_goal
                )

        # Resolve game if present
        game_obj: Game | None = None
        if campaign.game and isinstance(campaign.game, dict):
            game_id = campaign.game.get("id")
            if game_id:
                game_name = str(
                    campaign.game.get("name") or campaign.game.get("displayName") or "",
                )
                game_box_art = str(
                    campaign.game.get("boxArtUrl")
                    or campaign.game.get("boxArtURL")
                    or "",
                )
                game_slug = str(campaign.game.get("slug") or "")
                game_obj = self._get_or_create_game(
                    twitch_id=str(game_id),
                    display_name=game_name,
                    box_art_url=game_box_art,
                    source=source,
                    verbose=verbose,
                    slug=game_slug,
                )

        # Reward groups carry category objects with the same IDs as Twitch
        # games/categories, so create/update Game rows for them too.
        for group in campaign.reward_groups or []:
            for category in group.categories:
                self._get_or_create_game(
                    twitch_id=category.twitch_id,
                    display_name=category.name,
                    box_art_url=category.box_art_url or "",
                    source=source,
                    verbose=verbose,
                    slug=category.slug or "",
                )

        defaults: dict[str, Any] = {
            "name": campaign.name,
            "brand": campaign.brand,
            "starts_at": starts_at_dt,
            "ends_at": ends_at_dt,
            "changed_at": changed_at_dt,
            "first_seen_at": first_seen_at_dt,
            "version": campaign.version,
            "web_url": campaign.web_url or "",
            **unlock_defaults,
            "status": campaign.status,
            "summary": campaign.summary,
            "instructions": campaign.instructions,
            "external_url": campaign.external_url,
            "reward_value_url_param": campaign.reward_value_url_param,
            "about_url": campaign.about_url,
            "is_sitewide": campaign.is_sitewide,
            "game": game_obj,
            "image_url": normalize_twitch_image_url(
                campaign.image.image1x_url if campaign.image else "",
            ),
            "last_seen_at": self._get_observation_timestamp(),
            "data_source": source,
        }

        existing_reward: RewardCampaign | None = RewardCampaign.objects.filter(
            twitch_id=campaign.twitch_id,
        ).first()
        if (
            existing_reward is not None
            and existing_reward.last_seen_at is not None
            and existing_reward.last_seen_at > self._get_observation_timestamp()
        ):
            return

        # Merge mode: fill empty fields, never overwrite populated ones
        if existing_reward is not None and getattr(self, "_merge_mode", False):
            changed = False
            merge_fields = {
                "summary": campaign.summary,
                "instructions": campaign.instructions,
                "image_url": normalize_twitch_image_url(
                    campaign.image.image1x_url if campaign.image else "",
                ),
                "about_url": campaign.about_url,
                "external_url": campaign.external_url,
                "game": game_obj,
                "changed_at": changed_at_dt,
                "first_seen_at": first_seen_at_dt,
                "version": campaign.version,
                "web_url": campaign.web_url or "",
                **unlock_defaults,
            }
            for field, new_value in merge_fields.items():
                old_value = getattr(existing_reward, field, None)
                if not old_value and new_value:
                    setattr(existing_reward, field, new_value)
                    changed = True
            if changed:
                existing_reward.save(
                    update_fields=list(merge_fields.keys()),
                )
            if verbose:
                action_str = "Merged" if changed else "Skipped (merged)"
                display_name = (
                    f"{campaign.brand}: {campaign.name}"
                    if campaign.brand
                    else campaign.name
                )
                self.stdout.write(
                    f"{Fore.CYAN}→{Style.RESET_ALL} {action_str} reward "
                    f"campaign: {display_name}",
                )
            # Still sync individual rewards (merge semantics: fill empty
            # fields, never overwrite populated ones).
            self._sync_reward_campaign_rewards(
                campaign_obj=existing_reward,
                reward_schemas=campaign.rewards,
                verbose=verbose,
                merge=True,
            )
            self._sync_reward_campaign_groups(
                campaign_obj=existing_reward,
                group_schemas=campaign.reward_groups or [],
                verbose=verbose,
                merge=True,
            )
            return

        if skip_existing and existing_reward is not None:
            if verbose:
                self.stdout.write(
                    f"{Fore.YELLOW}→{Style.RESET_ALL} Skipped reward campaign: "
                    f"{campaign.name} (already exists)",
                )
            # Still sync individual rewards so existing campaigns gain their
            # rewards on re-import (like the drop-campaign skip path which
            # keeps accumulating channels and time-based drops).
            self._sync_reward_campaign_rewards(
                campaign_obj=existing_reward,
                reward_schemas=campaign.rewards,
                verbose=verbose,
                merge=False,
            )
            self._sync_reward_campaign_groups(
                campaign_obj=existing_reward,
                group_schemas=campaign.reward_groups or [],
                verbose=verbose,
                merge=False,
            )
            return

        reward_obj, created = RewardCampaign.objects.get_or_create(
            twitch_id=campaign.twitch_id,
            defaults=defaults,
        )
        updated = (
            self._save_reward_campaign_if_changed(reward_obj, defaults)
            if not created
            else True
        )

        if verbose and (created or updated):
            action = "Created" if created else "Updated"
            display_name = (
                f"{campaign.brand}: {campaign.name}"
                if campaign.brand
                else campaign.name
            )
            self.stdout.write(
                f"{Fore.GREEN}✓{Style.RESET_ALL} {action} reward campaign: "
                f"{display_name} (source: {source})",
            )

        # Sync individual rewards; when updating an existing campaign the
        # incoming reward list is authoritative, so drop stale entries.
        self._sync_reward_campaign_rewards(
            campaign_obj=reward_obj,
            reward_schemas=campaign.rewards,
            verbose=verbose,
            merge=False,
            delete_stale=not created,
        )
        self._sync_reward_campaign_groups(
            campaign_obj=reward_obj,
            group_schemas=campaign.reward_groups or [],
            verbose=verbose,
            merge=False,
            delete_stale=not created,
        )

    def _sync_reward_campaign_groups(  # ruff:ignore[too-many-statements]
        self,
        campaign_obj: RewardCampaign,
        group_schemas: list[SunkwiBotRewardGroupSchema],
        *,
        verbose: bool,
        merge: bool = False,
        delete_stale: bool = False,
    ) -> None:
        """Create/update reward groups, categories, and reward links.

        Args:
            campaign_obj: Parent reward campaign.
            group_schemas: Validated reward group schemas.
            verbose: Print per-record messages.
            merge: Only fill empty fields on existing groups.
            delete_stale: Delete groups no longer present in the incoming list.
        """
        incoming_ids: list[str] = []
        for position, group in enumerate(group_schemas):
            defaults: dict[str, Any] = {
                "reward_campaign": campaign_obj,
                "position": position,
            }
            requirement = group.requirement
            if requirement is not None:
                if requirement.minute_watched_goal is not None:
                    defaults["required_minutes"] = requirement.minute_watched_goal
                if requirement.subs_goal is not None:
                    defaults["required_subs"] = requirement.subs_goal
                if requirement.event_trigger_goal is not None:
                    defaults["required_events"] = requirement.event_trigger_goal
                if requirement.turbo_subs_goal is not None:
                    defaults["required_turbo_subs"] = requirement.turbo_subs_goal
            if group.repeat is not None:
                if group.repeat.every_hours is not None:
                    defaults["repeat_every_hours"] = group.repeat.every_hours
                if group.repeat.times is not None:
                    defaults["repeat_times"] = group.repeat.times

            group_obj, created = RewardCampaignGroup.objects.get_or_create(
                twitch_id=group.twitch_id,
                defaults=defaults,
            )
            if not created:
                if group_obj.reward_campaign_id != campaign_obj.pk:
                    continue
                if merge:
                    updates = self._fill_empty_updates(group_obj, defaults)
                else:
                    updates = self._drop_empty_updates(
                        group_obj,
                        defaults,
                        (
                            "required_minutes",
                            "required_subs",
                            "required_events",
                            "required_turbo_subs",
                            "repeat_every_hours",
                            "repeat_times",
                        ),
                    )
                self._save_if_changed(group_obj, updates)

            category_games: list[Game] = []
            for category in group.categories:
                game_obj = Game.objects.filter(twitch_id=category.twitch_id).first()
                if game_obj is not None:
                    category_games.append(game_obj)
            if category_games:
                if merge:
                    group_obj.categories.add(*category_games)
                else:
                    group_obj.categories.set(category_games)

            reward_ids = list(group.reward_ids)
            if not reward_ids:
                reward_ids = [
                    str(reward.get("id"))
                    for reward in group.rewards
                    if isinstance(reward, dict) and reward.get("id")
                ]
            if reward_ids:
                group_rewards = list(
                    Reward.objects.filter(twitch_id__in=reward_ids),
                )
                if group_rewards:
                    if merge:
                        group_obj.rewards.add(*group_rewards)
                    else:
                        group_obj.rewards.set(group_rewards)

            incoming_ids.append(group.twitch_id)
            if verbose:
                action = "Created" if created else "Updated"
                self.stdout.write(
                    f"{Fore.GREEN}✓{Style.RESET_ALL} {action} reward group: "
                    f"{group.twitch_id}",
                )

        if delete_stale and incoming_ids:
            campaign_obj.reward_groups.exclude(twitch_id__in=incoming_ids).delete()  # pyright: ignore[reportAttributeAccessIssue]

    def _sync_reward_campaign_rewards(
        self,
        campaign_obj: RewardCampaign,
        reward_schemas: list[SunkwiBotIndividualRewardSchema],
        *,
        verbose: bool,
        merge: bool = False,
        delete_stale: bool = False,
    ) -> None:
        """Create/update the individual rewards belonging to a reward campaign.

        Args:
            campaign_obj: The parent RewardCampaign.
            reward_schemas: Validated individual rewards from rewards.json.
            verbose: Print per-record messages.
            merge: If True, only fill empty fields on existing rewards.
            delete_stale: If True, delete rewards that are no longer part of
                the incoming reward list (full update semantics).
        """
        incoming_ids: list[str] = []
        for reward_schema in reward_schemas:
            self._process_reward_campaign_reward(
                reward_schema=reward_schema,
                campaign_obj=campaign_obj,
                verbose=verbose,
                merge=merge,
            )
            incoming_ids.append(reward_schema.twitch_id)

        if delete_stale and incoming_ids:
            campaign_obj.rewards.exclude(twitch_id__in=incoming_ids).delete()  # pyright: ignore[reportAttributeAccessIssue]

    def _process_reward_campaign_reward(
        self,
        reward_schema: SunkwiBotIndividualRewardSchema,
        campaign_obj: RewardCampaign,
        *,
        verbose: bool,
        merge: bool = False,
    ) -> None:
        """Create or update a single reward inside a reward campaign.

        Args:
            reward_schema: A validated individual reward schema.
            campaign_obj: The parent RewardCampaign.
            verbose: Print per-record messages.
            merge: If True, only fill empty fields on existing rewards.
        """
        earnable_until_dt = (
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

        existing = Reward.objects.filter(
            twitch_id=reward_schema.twitch_id,
        ).first()

        # Merge mode: fill empty fields, never overwrite populated ones
        if existing is not None and merge:
            changed = False
            merge_fields = [field for field in defaults if field != "reward_campaign"]
            for field in merge_fields:
                new_value = defaults[field]
                old_value = getattr(existing, field, None)
                if not old_value and new_value:
                    setattr(existing, field, new_value)
                    changed = True
            if changed:
                existing.save(update_fields=merge_fields)
            if verbose:
                action_str = "Merged" if changed else "Skipped (merged)"
                self.stdout.write(
                    f"{Fore.CYAN}→{Style.RESET_ALL} {action_str} reward: "
                    f"{reward_schema.name}",
                )
            return

        reward_obj, created = Reward.objects.get_or_create(
            twitch_id=reward_schema.twitch_id,
            defaults=defaults,
        )
        if not created:
            self._save_reward_if_changed(reward_obj, defaults)

        if verbose and created:
            self.stdout.write(
                f"{Fore.GREEN}✓{Style.RESET_ALL} Created reward: {reward_schema.name}",
            )

    # ------------------------------------------------------------------
    # Shared helpers
    # ------------------------------------------------------------------

    def _save_campaign_if_changed(
        self,
        campaign_obj: DropCampaign,
        defaults: dict[str, Any],
    ) -> bool:
        """Save a campaign without replacing populated fields with empty values.

        SunkwiBOT snapshots can briefly omit descriptive fields that were
        present in another response (for example an older SunkwiBOT commit or
        a TwitchDropsMiner file). Those responses must not erase the richer
        data already stored on the campaign.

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
                    "changed_at",
                    "description",
                    "details_url",
                    "end_at",
                    "event_based_drops",
                    "first_seen_at",
                    "image_url",
                    "name",
                    "start_at",
                    "version",
                    "web_url",
                ),
            ),
        )

    def _save_time_based_drop_if_changed(
        self,
        drop_obj: TimeBasedDrop,
        defaults: dict[str, Any],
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
            self._drop_empty_updates(
                drop_obj,
                defaults,
                (
                    "name",
                    "precondition_drops",
                    "requires_drop_ids",
                ),
            ),
        )

    def _save_benefit_if_changed(
        self,
        benefit_obj: DropBenefit,
        defaults: dict[str, Any],
    ) -> bool:
        """Save a benefit without erasing populated descriptive fields.

        Args:
            benefit_obj: The existing benefit to update.
            defaults: Incoming field values.

        Returns:
            True if the object was saved, False if no changes were detected.
        """
        filtered = self._drop_empty_updates(
            benefit_obj,
            defaults,
            (
                "distribution_type",
                "image_asset_url",
                "kind",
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

    def _save_reward_campaign_if_changed(
        self,
        campaign_obj: RewardCampaign,
        defaults: dict[str, Any],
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
                    "changed_at",
                    "ends_at",
                    "external_url",
                    "first_seen_at",
                    "game",
                    "image_url",
                    "instructions",
                    "name",
                    "reward_value_url_param",
                    "starts_at",
                    "status",
                    "summary",
                    "unlock_required_events",
                    "unlock_required_minutes",
                    "unlock_required_subs",
                    "unlock_required_turbo_subs",
                    "version",
                    "web_url",
                ),
            ),
        )

    def _save_reward_if_changed(
        self,
        reward_obj: Reward,
        defaults: dict[str, Any],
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
        obj: Model,  # type: ignore[valid-type]
        defaults: dict[str, Any],
        field_names: tuple[str, ...],
    ) -> dict[str, Any]:
        """Ignore empty incoming values for fields that already have data.

        Args:
            obj: The existing model instance.
            defaults: Incoming field values.
            field_names: Fields that should never be cleared by an empty value.

        Returns:
            The filtered field values.
        """
        filtered: dict[str, Any] = dict(defaults)
        for field_name in field_names:
            if not filtered.get(field_name) and getattr(obj, field_name, None):
                filtered.pop(field_name, None)
        return filtered

    @staticmethod
    def _fill_empty_updates(
        obj: Model,  # type: ignore[valid-type]
        defaults: dict[str, Any],
    ) -> dict[str, Any]:
        """Keep only incoming values for fields currently empty on ``obj``.

        Args:
            obj: Existing model instance.
            defaults: Incoming field values.

        Returns:
            Mapping containing only fields whose current value is empty.
        """
        return {
            field: new_value
            for field, new_value in defaults.items()
            if not getattr(obj, field, None) and new_value
        }

    def _save_if_changed(self, obj: Model, defaults: dict[str, Any]) -> bool:  # type: ignore[valid-type]
        """Save the model instance only when data actually changed.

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

    def _get_observation_timestamp(self) -> datetime:
        """Return the observation timestamp for this command run.

        Returns:
            Timestamp of the import run.
        """
        return getattr(self, "_observation_timestamp", None) or timezone.now()

    def _append_operation_name(
        self,
        campaign_obj: DropCampaign,
        operation_name: str,
    ) -> None:
        """Append an operation/source name without replacing existing entries.

        Args:
            campaign_obj: Campaign to update.
            operation_name: GraphQL operation or import source label.
        """
        if operation_name and operation_name not in campaign_obj.operation_names:
            campaign_obj.operation_names.append(operation_name)
            campaign_obj.save(update_fields=["operation_names"])

    def _get_or_create_organization(
        self,
        twitch_id: str,
        name: str,
        *,
        verbose: bool,
    ) -> Organization:
        """Get or create an organization.

        Args:
            twitch_id: Twitch organization ID.
            name: Organization name.
            verbose: Print per-record messages.

        Returns:
            Organization instance.
        """
        cached = self._org_cache.get(twitch_id)
        if cached is not None:
            updates = self._drop_empty_updates(cached, {"name": name}, ("name",))
            if getattr(self, "_merge_mode", False):
                updates = self._fill_empty_updates(cached, updates)
            self._save_if_changed(cached, updates)
            return cached

        org_obj, created = Organization.objects.get_or_create(
            twitch_id=twitch_id,
            defaults={"name": name},
        )
        if not created:
            updates = self._drop_empty_updates(
                org_obj,
                {"name": name},
                ("name",),
            )
            if getattr(self, "_merge_mode", False):
                updates = self._fill_empty_updates(org_obj, updates)
            self._save_if_changed(org_obj, updates)
        if verbose and created:
            self.stdout.write(
                f"{Fore.GREEN}✓{Style.RESET_ALL} Created organization: {name}",
            )

        self._org_cache[twitch_id] = org_obj
        return org_obj

    def _get_or_create_game(
        self,
        twitch_id: str,
        display_name: str,
        box_art_url: str,
        source: str,  # ruff:ignore[unused-method-parameter]
        *,
        verbose: bool,
        org_obj: Organization | None = None,
        slug: str = "",
    ) -> Game:
        """Get or create a game.

        Args:
            twitch_id: Twitch game ID.
            display_name: Game display name.
            box_art_url: Box art URL.
            source: Data source label.
            verbose: Print per-record messages.
            org_obj: Optional organization to assign as owner of the game.
            slug: Optional game slug.

        Returns:
            Game instance.
        """
        normalized_box_art: str = normalize_twitch_image_url(box_art_url)

        cached = self._game_cache.get(twitch_id)
        if cached is not None:
            updates: dict[str, Any] = {
                "display_name": display_name,
                "box_art": normalized_box_art,
            }
            if slug:
                updates["slug"] = slug
            cached_updates = self._drop_empty_updates(
                cached,
                updates,
                ("display_name", "box_art", "slug"),
            )
            if getattr(self, "_merge_mode", False):
                cached_updates = self._fill_empty_updates(cached, cached_updates)
            self._save_if_changed(cached, cached_updates)
            return cached

        defaults: dict[str, Any] = {
            "display_name": display_name,
            "name": display_name,
            "box_art": normalized_box_art,
        }
        if slug:
            defaults["slug"] = slug
        game_obj, created = Game.objects.get_or_create(
            twitch_id=twitch_id,
            defaults=defaults,
        )
        if not created:
            update_defaults: dict[str, Any] = {
                "display_name": display_name,
                "name": display_name,
            }
            if normalized_box_art:
                update_defaults["box_art"] = normalized_box_art
            if slug:
                update_defaults["slug"] = slug
            updates = self._drop_empty_updates(
                game_obj,
                update_defaults,
                ("display_name", "name", "box_art", "slug"),
            )
            if getattr(self, "_merge_mode", False):
                updates = self._fill_empty_updates(game_obj, updates)
            self._save_if_changed(game_obj, updates)
        # Assign owner organization if provided
        if (
            org_obj is not None
            and not game_obj.owners.filter(
                pk=org_obj.pk,
            ).exists()
        ):
            game_obj.owners.add(org_obj)
            if verbose:
                self.stdout.write(
                    f"{Fore.GREEN}✓{Style.RESET_ALL} Assigned owner "
                    f"{org_obj.name} to game {display_name}",
                )
        if verbose and created:
            self.stdout.write(
                f"{Fore.GREEN}✓{Style.RESET_ALL} Created game: {display_name}",
            )

        self._game_cache[twitch_id] = game_obj
        return game_obj
