# Contributing to TTVDrops

Contributions are welcome. This file covers local development, deployment, background
jobs, and management commands.

## Contents

- [Contributing to TTVDrops](#contributing-to-ttvdrops)
  - [Contents](#contents)
  - [Before you start](#before-you-start)
  - [Development](#development)
  - [Docker deployment](#docker-deployment)
    - [Migrating from a host install](#migrating-from-a-host-install)
  - [Host install (Arch Linux)](#host-install-arch-linux)
    - [systemd services](#systemd-services)
  - [Background jobs (Celery)](#background-jobs-celery)
  - [Management commands](#management-commands)
    - [Import drops](#import-drops)
    - [Post to Bluesky](#post-to-bluesky)
    - [Build history from old response files](#build-history-from-old-response-files)
      - [Backfill history only](#backfill-history-only)
    - [Replace cached images](#replace-cached-images)
    - [Import chat badges](#import-chat-badges)
    - [Create a DB backup](#create-a-db-backup)
  - [Linux file permissions](#linux-file-permissions)

## Before you start

Requirements:

- Python 3.14+
- [uv](https://docs.astral.sh/uv/)
- PostgreSQL
- Valkey or Redis (for background jobs)

Workflow:

1. Fork the repository.
2. Create a feature branch (`git checkout -b feature/my-feature`).
3. Install dependencies with `uv sync`.
4. Rename `.env.example` to `.env` and configure PostgreSQL.
5. Make your changes.
6. Run tests with `uv run pytest`.
7. Submit a pull request.

Found a bug? [Open an issue](https://github.com/TheLovinator1/ttvdrops/issues/new) with
what you expected, what happened, and steps to reproduce.

## Development

```bash
uv sync
uv run python manage.py createsuperuser
uv run python manage.py makemigrations
uv run python manage.py migrate
uv run python manage.py collectstatic
uv run python manage.py runserver
uv run pytest
```

## Docker deployment

Docker Compose runs PostgreSQL, Valkey, Gunicorn, two Celery workers, and Celery Beat. The
image includes `git` and `pg_dump`, so no host-side programs are needed.

1. Create `.env` and set `DJANGO_SECRET_KEY`, the Twitch credentials, and `DEBUG=False`
   for production:

   ```bash
   cp .env.example .env
   ```

   Keep `DEBUG=True` for local testing; otherwise `ALLOWED_HOSTS` is fixed to
   `ttvdrops.org`. `POSTGRES_PASSWORD` must be non-empty because the database
   container does not fall back to defaults.

2. `compose.yaml` is pinned to the production layout:

   - `/mnt/Docker/Data/ttvdrops/app` for `media/`, `staticfiles/`, and `datasets/`
   - `/mnt/Docker/Data/ttvdrops/postgres` for PostgreSQL (mounted at
     `/var/lib/postgresql`, since PG 18 keeps `PGDATA` in `18/docker`)
   - `/mnt/Docker/Data/ttvdrops/valkey` for Valkey
   - `/mnt/fourteen/Data/Responses` for `pending/`, `imported/`, and `broken/`
   - container user `1001:1002` (UID 1001, GID of the `responses` group)

   Make sure those directories exist and are writable by that user, or edit the bind
   mounts and `user:` in `compose.yaml` to match your host.

3. Start the stack. The image comes from the Forgejo registry:

   ```bash
   docker compose pull
   docker compose up -d
   ```

   Log in first if the registry is private:

   ```bash
   docker login git.lovinator.space
   ```

4. Optional: create an admin and follow the logs:

   ```bash
   docker compose exec web python manage.py createsuperuser
   docker compose logs -f web celery-worker celery-images celery-beat
   ```

The site is published on `127.0.0.1:8000` (edit the `web` port mapping in `compose.yaml`
to change it). `/static/` and `/media/` are under `/mnt/Docker/Data/ttvdrops/app`, so point
the reverse proxy there. All data lives on host bind mounts, so `docker compose down` and
`down -v` leave it untouched.

| Action                     | Command                                                                                                    |
| -------------------------- | ---------------------------------------------------------------------------------------------------------- |
| Stop                       | `docker compose down`                                                                                      |
| Stop and remove containers | `docker compose down -v` (data stays on the bind mounts)                                                   |
| Shell in the web container | `docker compose exec web sh`                                                                               |
| Run a management command   | `docker compose exec web python manage.py <command>`                                                       |
| Import pending drops       | `docker compose exec web python manage.py better_import_drops /srv/ttvdrops/responses/pending --recursive` |
| Create a database backup   | `docker compose exec celery-worker python manage.py backup_db`                                             |
| Flower task monitor        | `docker compose --profile monitoring up -d`, then open <http://127.0.0.1:5555>                             |

### Migrating from a host install

Move the host install's data directory into the bind mount before the first start:

```bash
sudo mkdir -p /mnt/Docker/Data/ttvdrops
sudo mv ~/.local/share/TTVDrops /mnt/Docker/Data/ttvdrops/app

# Keep the old proxy path working, or update the proxy roots instead.
sudo ln -s /mnt/Docker/Data/ttvdrops/app ~/.local/share/TTVDrops
```

Restore an existing PostgreSQL dump before starting the app:

```bash
pg_dump -Fc -U ttvdrops ttvdrops > /tmp/ttvdrops.dump
docker compose up -d db
docker compose exec -T db pg_restore -U ttvdrops -d ttvdrops --clean --if-exists < /tmp/ttvdrops.dump
docker compose pull
docker compose up -d
```

## Host install (Arch Linux)

Install and initialize PostgreSQL, then start the service:

```bash
sudo pacman -S postgresql
sudo -u postgres initdb -D /var/lib/postgres/data
sudo systemctl enable --now postgresql
```

Create a local role and database:

```bash
sudo -u postgres createuser -P ttvdrops
sudo -u postgres createdb -O ttvdrops ttvdrops
```

Point Django at the unix socket used by Arch (`/run/postgresql`):

```env
POSTGRES_USER=ttvdrops
POSTGRES_PASSWORD=your_password
POSTGRES_DB=ttvdrops
POSTGRES_HOST=/run/postgresql
POSTGRES_PORT=5432
```

### systemd services

```bash
sudo useradd --create-home --home-dir /home/ttvdrops --shell /bin/fish ttvdrops
sudo passwd ttvdrops
sudo usermod -aG wheel ttvdrops
su - ttvdrops
git clone https://git.lovinator.space/TheLovinator/ttvdrops.git
cd ttvdrops
uv sync --no-dev

# Edit .env with the correct database credentials and other settings, then run migrations:
uv run python manage.py migrate
```

Install the systemd service from the repo:

```bash
sudo install -m 0644 tools/systemd/ttvdrops.socket /etc/systemd/system/ttvdrops.socket
sudo install -m 0644 tools/systemd/ttvdrops.service /etc/systemd/system/ttvdrops.service
```

Enable and start the service:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now ttvdrops.socket
sudo systemctl enable --now ttvdrops.service

curl --unix-socket /run/ttvdrops/ttvdrops.sock https://ttvdrops.org
```

Enable the Celery workers and Beat services:

```bash
sudo install -m 0644 tools/systemd/ttvdrops-celery-worker.service /etc/systemd/system/
sudo install -m 0644 tools/systemd/ttvdrops-celery-images.service /etc/systemd/system/
sudo install -m 0644 tools/systemd/ttvdrops-celery-beat.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ttvdrops-celery-worker.service
sudo systemctl enable --now ttvdrops-celery-images.service
sudo systemctl enable --now ttvdrops-celery-beat.service
```

Optional task monitor (Flower):

```bash
sudo install -m 0644 tools/systemd/ttvdrops-flower.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ttvdrops-flower.service
```

Flower listens on `127.0.0.1:5555`. Reach it through an SSH tunnel:

```bash
ssh -L 5555:127.0.0.1:5555 ttvdrops@apollo
```

Then open <http://localhost:5555>.

Set `TTVDROPS_PENDING_DIR` in `.env` to the directory where Twitch JSON drop files are
dropped:

```env
TTVDROPS_PENDING_DIR=/mnt/fourteen/Data/Responses/pending
```

## Background jobs (Celery)

Celery powers all periodic and background work. Four services are required:

| Service file                     | Queues                              | Purpose                                         |
| -------------------------------- | ----------------------------------- | ----------------------------------------------- |
| `ttvdrops-celery-worker.service` | `imports`, `api-fetches`, `default` | Twitch/Kick/Chzzk imports, API fetches, backups |
| `ttvdrops-celery-images.service` | `image-downloads`                   | Image downloads and WebP/AVIF encoding          |
| `ttvdrops-celery-beat.service`   | -                                   | Periodic task scheduler (Beat)                  |

Image work runs on its own pool so a large backlog cannot block imports.

Start workers manually during development:

```bash
# Imports, API fetches, and default tasks
uv run celery -A config worker --queues imports,api-fetches,default --loglevel=info

# Image downloads and encoding
uv run celery -A config worker --queues image-downloads --hostname images@%h --loglevel=info

# Beat scheduler (requires database Beat tables, run migrate first)
uv run celery -A config beat --scheduler django_celery_beat.schedulers:DatabaseScheduler --loglevel=info

# Monitor tasks in the browser (optional)
uv run celery -A config flower --address=127.0.0.1 --port=5555
```

Periodic tasks configured via `CELERY_BEAT_SCHEDULE`:

| Task                                     | Schedule         | Queue             |
| ---------------------------------------- | ---------------- | ----------------- |
| `twitch.tasks.scan_pending_twitch_files` | every 10 s       | `imports`         |
| `kick.tasks.import_kick_drops`           | :01/:16/:31/:46  | `api-fetches`     |
| `chzzk.tasks.discover_chzzk_campaigns`   | every 1 h        | `api-fetches`     |
| `twitch.tasks.backup_database`           | daily 02:15 UTC  | `default`         |
| `twitch.tasks.download_all_images`       | Sunday 04:00 UTC | `image-downloads` |
| `twitch.tasks.import_chat_badges`        | Sunday 03:00 UTC | `api-fetches`     |

Image downloads also run immediately on record creation via `post_save` signals
(`Game`, `DropCampaign`, `DropBenefit`, `RewardCampaign`).

When `BLUESKY_ENABLED=true`, new Twitch and Kick campaigns also enqueue a
`core.tasks.publish_bluesky_post` job on the `default` queue. Chzzk drops are not posted.
Historical replay via `build_history` suppresses these jobs automatically.

## Management commands

### Import drops

```bash
uv run python manage.py better_import_drops <file|dir> [--recursive] [--verbose] [--crash-on-error] [--skip-broken-moves] [--keep-files]
```

### Post to Bluesky

Create an app password in Bluesky under *Settings → Privacy and Security → App
Passwords*, then add this to `.env`:

```env
BLUESKY_ENABLED=true
BLUESKY_HANDLE=your-handle.bsky.social
BLUESKY_APP_PASSWORD=xxxx-xxxx-xxxx-xxxx
BLUESKY_SERVICE_URL=https://bsky.social
```

With that enabled, every newly imported campaign is posted to Bluesky once. A
`BlueskyPost` row records the platform/drop pair so retries and imports cannot create
duplicate posts.

Bluesky lets clients supply `createdAt`, so older drops can be backdated. Use
`backfill_bluesky` to fill the feed backwards; timestamped posts appear at their original
position in chronological feeds:

```bash
# Preview everything that would be posted
uv run python manage.py backfill_bluesky --dry-run

# Post all unposted drops as fast as Bluesky accepts them, oldest discovery first
uv run python manage.py backfill_bluesky

# One platform, only the last 30 days, newest first, at most 50 posts
uv run python manage.py backfill_bluesky --platform twitch --days 30 --order newest --limit 50

# Use campaign start dates instead of discovery dates
uv run python manage.py backfill_bluesky --timestamp start --since 2025-01-01 --until 2025-12-31
```

Useful options: `--platform {all,twitch,kick}`, `--timestamp {discovered,start}`,
`--order {oldest,newest}`, `--limit N`, `--days N`, `--since ISO`, `--until ISO`, and
`--dry-run`.

Posts are sent back-to-back. Bluesky's documented write limit is 5,000 points/hour, with
each record create costing 3 points (~1,666/hour); if you hit it, the client honors
`Retry-After`/backoff on HTTP 429 instead of giving up. A session is reused for the whole
backfill run and refreshed automatically.

### Build history from old response files

`build_history` replays historical Twitch JSON files and backdates their `django-pghistory`
events to the timestamp embedded in each filename.

```bash
uv run python manage.py build_history <file|dir> [--recursive] [--dry-run]
```

- The default path is `TTVDROPS_IMPORTED_DIR`.
- Source files are strictly read-only: they are never moved, renamed, or deleted.
- Files without a parsable timestamp are copied to
  `history_missing_timestamp/<relative source path>/` in the project directory and
  skipped. The originals stay where they are.
- Completed files are recorded in `pghistory` context metadata, so a rerun resumes
  automatically without reprocessing them.

Browse the resulting changelog at `/twitch/history/`. Campaign, game, organization,
channel, and reward-campaign detail pages also link to their own history pages.

#### Backfill history only

To add historical events to a database that already contains live data without changing
the live archive tables:

```bash
uv run python manage.py build_history <file|dir> --recursive --history-only
```

History-only mode writes pghistory event rows and leaves campaigns, drops, benefits,
games, organizations, and channels untouched. It is resumable and backdates events to
the filename timestamps. Missing channel display names fall back to the lowercase login
in source files; replayed events keep the existing display name and accumulate every
observed name in the channel's `display_names` list, so localized names such as `象先輩`
and the login `zousenpai` are both retained.

To delete all existing pghistory events and contexts first, then rebuild the timeline
from the files:

```bash
uv run python manage.py build_history <file|dir> --recursive --history-only --reset-history
```

`--reset-history` deletes live-import history too. It does not modify the live
campaign/drop/game rows.

### Replace cached images

Re-download already-cached Twitch images from their normalized high-resolution URLs:

```bash
uv run python manage.py replace_downloaded_images
uv run python manage.py replace_downloaded_images --model games
uv run python manage.py replace_downloaded_images --dry-run
```

The command replaces the original file, removes stale WebP/AVIF variants, and
regenerates missing modern-format files. Use `--include-missing` to also fill in records
that do not have a local image yet.

The conversion command also generates 64×85 WebP/AVIF thumbnails for game box art, which
the dashboard uses instead of the full 600×800 originals. Run it once after deploying to
backfill existing images:

```bash
uv run python manage.py convert_images_to_modern_formats
```

### Import chat badges

Import Twitch's global chat badges for archival and reference:

```bash
uv run python manage.py import_chat_badges
```

Requires `TWITCH_CLIENT_ID` and `TWITCH_CLIENT_SECRET` environment variables to be set.

### Create a DB backup

Create a zstd-compressed SQL and JSON dump of the platform dataset tables (`twitch_`, `kick_`, and `chzzk_`, excluding pghistory event tables) in the datasets directory:

```bash
uv run python manage.py backup_db
```

Optional arguments:

```bash
uv run python manage.py backup_db --output-dir "<path>" --prefix "ttvdrops"
```

## Linux file permissions

```bash
sudo chown -R ttvdrops:http /mnt/Docker/Data/ttvdrops/app/media/
sudo find /mnt/Docker/Data/ttvdrops/app/media -type d -exec chmod 2775 {} \;
sudo find /mnt/Docker/Data/ttvdrops/app/media -type f -exec chmod 664 {} \;

sudo chown -R ttvdrops:http /mnt/Docker/Data/ttvdrops/app/datasets/
sudo find /mnt/Docker/Data/ttvdrops/app/datasets -type d -exec chmod 2775 {} \;
sudo find /mnt/Docker/Data/ttvdrops/app/datasets -type f -exec chmod 664 {} \;
```
