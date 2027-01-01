import json
import os
import shutil
import subprocess  # ruff:ignore[suspicious-subprocess-import]
from compression import zstd
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from tempfile import TemporaryFile
from typing import TYPE_CHECKING
from typing import Protocol

from django.apps import apps
from django.conf import settings
from django.core.management.base import BaseCommand
from django.core.management.base import CommandError
from django.db import connection as django_connection
from django.db import transaction
from django.utils import timezone
from psycopg import sql

from core.cache import bump_version

if TYPE_CHECKING:
    from argparse import ArgumentParser
    from collections.abc import Generator
    from collections.abc import Iterator


class SupportsStr(Protocol):
    """Protocol for values that provide a string representation."""

    def __str__(self) -> str: ...


DATASET_TABLE_PREFIXES: tuple[str, ...] = (
    "twitch_",
    "kick_",
    "chzzk_",
    "facepunch_",
    "overwatch_",
    "publishers_",
)


class Command(BaseCommand):
    """Create compressed SQL and JSON copies of the public dataset tables."""

    help = "Back up public dataset tables as compressed SQL and JSON."

    def add_arguments(self, parser: ArgumentParser) -> None:
        """Define arguments for the backup command."""
        parser.add_argument(
            "--output-dir",
            default=str(settings.DATA_DIR / "datasets"),
            help="Directory where the backup will be written.",
        )
        parser.add_argument(
            "--prefix",
            default="ttvdrops",
            help="Filename prefix for the backup file.",
        )

    def handle(self, **options: str) -> None:
        """Create a matching set of zstd-compressed backups.

        Args:
            **options: Command-line options for output directory and filename prefix.

        Raises:
            CommandError: When the database cannot be backed up.
        """
        output_dir: Path = Path(options["output_dir"]).expanduser()
        prefix: str = str(options["prefix"]).strip() or "ttvdrops"
        if Path(prefix).name != prefix:
            msg = "The backup prefix must be a filename, without directories."
            raise CommandError(msg)
        output_dir.mkdir(parents=True, exist_ok=True)

        if django_connection.vendor != "postgresql":
            msg = f"Unsupported database backend: {django_connection.vendor}"
            raise CommandError(msg)

        allowed_tables = _get_dataset_tables()
        if not allowed_tables:
            self.stdout.write(
                self.style.WARNING("No dataset tables found to back up."),
            )
            return

        stamp = f"{prefix}-{timezone.localtime():%Y%m%d-%H%M%S}"
        output_path = output_dir / f"{stamp}.sql.zst"
        json_path = output_dir / f"{stamp}.json.zst"

        # Only publish completed database exports on /datasets/.
        with TemporaryDirectory(dir=output_dir) as temporary:
            staging = Path(temporary)
            with _database_snapshot() as snapshot:
                _write_postgres_dump(
                    staging / output_path.name,
                    allowed_tables,
                    snapshot=snapshot,
                )
                _write_json_dump(staging / json_path.name, allowed_tables)
            (staging / json_path.name).replace(json_path)
            (staging / output_path.name).replace(output_path)

        if output_dir.resolve() == (settings.DATA_DIR / "datasets").resolve():
            bump_version("datasets")

        created_at: datetime = datetime.fromtimestamp(
            output_path.stat().st_mtime,
            tz=timezone.get_current_timezone(),
        )
        self.stdout.write(
            self.style.SUCCESS(
                f"Backup created: {output_path} (updated {created_at.isoformat()})",
            ),
        )
        self.stdout.write(self.style.SUCCESS(f"JSON backup created: {json_path}"))
        self.stdout.write(self.style.SUCCESS(f"Included tables: {len(allowed_tables)}"))


@contextmanager
def _database_snapshot() -> Generator[str | None]:
    """Let pg_dump and the JSON export see the same committed data.

    Yields:
        The exported snapshot ID, or None inside a caller-managed transaction.
    """
    if django_connection.in_atomic_block:
        # An existing transaction may have already queried or changed the database.
        yield None
        return
    with transaction.atomic(), django_connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        cursor.execute("SELECT pg_export_snapshot()")
        yield cursor.fetchone()[0]


def _get_pghistory_tables() -> set[str]:
    """Fetch all pghistory event and context table names.

    Returns:
        Set of pghistory table names to exclude from datasets.
    """
    tables: set[str] = {"pghistory_context"}
    for model in apps.get_models():
        event_model = getattr(model, "pgh_event_model", None)
        if event_model is not None:
            tables.add(event_model._meta.db_table)  # ruff:ignore[private-member-access]
    return tables


def _get_dataset_tables() -> list[str]:
    """Fetch all public dataset tables, excluding pghistory tables.

    Returns:
        Sorted list of table names containing public drop and campaign data.
    """
    excluded_tables = _get_pghistory_tables()
    tables: set[str] = set()
    for prefix in DATASET_TABLE_PREFIXES:
        tables.update(_get_allowed_tables(prefix))

    return sorted(table for table in tables if table not in excluded_tables)


def _get_allowed_tables(prefix: str) -> list[str]:
    """Fetch table names that match the allowed prefix.

    Args:
        prefix: Table name prefix to include.

    Returns:
        List of table names.
    """
    with django_connection.cursor() as cursor:
        cursor.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND starts_with(tablename, %s) ORDER BY tablename",
            [prefix],
        )
        return [row[0] for row in cursor.fetchall()]


def _write_postgres_dump(
    output_path: Path,
    tables: list[str],
    *,
    snapshot: str | None = None,
) -> None:
    """Write a PostgreSQL dump using pg_dump into a zstd-compressed file.

    Args:
        output_path: Destination path for the zstd file.
        tables: Table names to include.
        snapshot: Optional PostgreSQL snapshot shared with the JSON dump.

    Raises:
        CommandError: When the PostgreSQL client tools fail or are missing.
    """
    pg_dump_path = shutil.which("pg_dump")
    pg_restore_path = shutil.which("pg_restore")
    if not pg_dump_path or not pg_restore_path:
        msg = "Install the PostgreSQL client tools (pg_dump and pg_restore) and retry."
        raise CommandError(msg)

    settings_dict = django_connection.settings_dict
    env = os.environ.copy()
    password = settings_dict.get("PASSWORD")
    if password:
        env["PGPASSWORD"] = str(password)

    cmd = [
        pg_dump_path,
        "--format=custom",
        "--compress=1",
        "--no-privileges",
        "--column-inserts",
        "--quote-all-identifiers",
        "--encoding=UTF8",
        "--dbname",
        str(settings_dict.get("NAME", "")),
    ]

    host = settings_dict.get("HOST")
    port = settings_dict.get("PORT")
    user = settings_dict.get("USER")

    if host:
        cmd.extend(["--host", str(host)])
    if port:
        cmd.extend(["--port", str(port)])
    if user:
        cmd.extend(["--username", str(user)])
    if snapshot:
        cmd.extend(["--snapshot", snapshot])

    for table in tables:
        cmd.extend(["-t", f"public.{table}"])

    with TemporaryDirectory(dir=output_path.parent) as temp:
        archive = Path(temp) / "dataset.dump"
        catalog = Path(temp) / "dataset.list"
        try:
            subprocess.run(  # ruff:ignore[subprocess-without-shell-equals-true]
                [*cmd, "--file", str(archive)],
                env=env,
                check=True,
                capture_output=True,
            )
            listing = subprocess.run(  # ruff:ignore[subprocess-without-shell-equals-true]
                [pg_restore_path, "--list", str(archive)],
                check=True,
                capture_output=True,
            ).stdout
        except subprocess.CalledProcessError as exc:
            msg = exc.stderr.decode(errors="replace").strip()
            raise CommandError(msg) from exc

        # A table-only dump includes Django's history triggers but omits their
        # functions and event tables. Filter the catalog, never the captured HTML.
        catalog.write_bytes(
            b"".join(
                line
                for line in listing.splitlines(keepends=True)
                if not (b" TRIGGER " in line and b"pgtrigger_" in line)
            ),
        )
        _render_sql(pg_restore_path, archive, catalog, output_path)


def _render_sql(
    pg_restore: str,
    archive: Path,
    catalog: Path,
    output_path: Path,
) -> None:
    cmd = [
        pg_restore,
        "--clean",
        "--if-exists",
        "--no-owner",
        "--no-privileges",
        "--use-list",
        str(catalog),
        "--file=-",
        str(archive),
    ]
    with (
        TemporaryFile() as errors,
        subprocess.Popen(  # ruff:ignore[subprocess-without-shell-equals-true]
            cmd,
            stdout=subprocess.PIPE,
            stderr=errors,
        ) as process,
        zstd.open(output_path, "wb") as compressed,
    ):
        if process.stdout is None:
            process.kill()
            msg = "pg_restore did not open an output stream."
            raise CommandError(msg)
        shutil.copyfileobj(process.stdout, compressed)
        if process.wait():
            errors.seek(0)
            msg = errors.read().decode(errors="replace").strip()
            raise CommandError(msg)


def _json_default(value: bytes | SupportsStr) -> str:
    """Convert non-serializable values to JSON-compatible strings.

    Args:
        value: Value to convert.

    Returns:
        String representation.
    """
    if isinstance(value, bytes):
        return value.hex()
    return str(value)


def _decode_snapshot_json(record: dict) -> None:
    """Decode the JSONB fields returned as text by a raw PostgreSQL cursor."""
    for field in ("content", "aliases"):
        if isinstance(record.get(field), str):
            record[field] = json.loads(record[field])


def _json_records(table: str) -> Iterator[dict]:
    # Avoid loading the entire dataset into memory, especially captured pages.
    with django_connection.chunked_cursor() as cursor:
        cursor.execute(
            sql.SQL("SELECT * FROM {}").format(sql.Identifier("public", table)),
        )
        columns = [col[0] for col in cursor.description]
        snapshot_tables = {
            "facepunch_snapshot",
            "overwatch_snapshot",
            "publishers_snapshot",
        }
        while rows := cursor.fetchmany(20 if table in snapshot_tables else 500):
            for row in rows:
                record = dict(zip(columns, row, strict=True))
                if table in snapshot_tables:
                    _decode_snapshot_json(record)
                yield record


def _write_json_dump(output_path: Path, tables: list[str]) -> None:
    """Write a JSON dump of all tables into a zstd-compressed file.

    Args:
        output_path: Destination path for the zstd file.
        tables: Table names to include.
    """
    with zstd.open(output_path, "wt", encoding="utf-8") as handle:
        handle.write("{")
        for index, table in enumerate(tables):
            if index:
                handle.write(",")
            handle.write(json.dumps(table) + ":[")
            for position, record in enumerate(_json_records(table)):
                if position:
                    handle.write(",")
                handle.write(json.dumps(record, default=_json_default))
            handle.write("]")
        handle.write("}")
