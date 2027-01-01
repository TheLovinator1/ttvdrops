import logging
import os
import sys
from pathlib import Path
from typing import Any

import sentry_sdk
from celery.schedules import crontab
from dotenv import load_dotenv
from platformdirs import user_data_dir

from publishers.sources import LIVE_PUBLISHERS

logger: logging.Logger = logging.getLogger("ttvdrops.settings")

load_dotenv(verbose=True)

TRUE_VALUES: set[str] = {"1", "true", "yes", "y", "on"}


def env_bool(key: str, *, default: bool = False) -> bool:
    """Read a boolean from the environment, accepting common truthy values.

    Returns:
        bool: Parsed boolean value or the provided default when unset.
    """
    value: str | None = os.getenv(key)
    if value is None:
        return default
    return value.strip().lower() in TRUE_VALUES


def env_int(key: str, default: int) -> int:
    """Read an integer from the environment with a fallback default.

    Returns:
        int: Parsed integer value or the provided default when unset.
    """
    value: str | None = os.getenv(key)
    return int(value) if value is not None else default


DEBUG: bool = env_bool(key="DEBUG", default=True)
TESTING: bool = (
    env_bool(key="TESTING", default=False)
    or "test" in sys.argv
    or "PYTEST_VERSION" in os.environ
)


def get_data_dir() -> Path:
    r"""Get the directory where the application data will be stored.

    This directory is created if it does not exist.

    Returns:
        Path: The directory where the application data will be stored.

            For example, on Windows, it might be:
            `C:\Users\lovinator\AppData\Roaming\TheLovinator\TTVDrops`

            In this directory, application data such as media and static files will be stored.
    """
    data_dir: str = user_data_dir(
        appname="TTVDrops",
        appauthor="TheLovinator",
        roaming=True,
        ensure_exists=True,
    )
    return Path(data_dir)


DATA_DIR: Path = get_data_dir()

ADMINS: list[tuple[str, str]] = [("Joakim Hellsén", "tlovinator@gmail.com")]
BASE_DIR: Path = Path(__file__).resolve().parent.parent
ROOT_URLCONF = "config.urls"
SECRET_KEY: str = os.getenv("DJANGO_SECRET_KEY", default="")
if not SECRET_KEY:
    logger.error("DJANGO_SECRET_KEY environment variable is not set.")
    sys.exit(1)

DEFAULT_FROM_EMAIL: str | None = os.getenv(key="EMAIL_HOST_USER", default=None)
EMAIL_HOST: str = os.getenv(key="EMAIL_HOST", default="smtp.gmail.com")
EMAIL_HOST_PASSWORD: str | None = os.getenv(key="EMAIL_HOST_PASSWORD", default=None)
EMAIL_HOST_USER: str | None = os.getenv(key="EMAIL_HOST_USER", default=None)
EMAIL_PORT: int = env_int(key="EMAIL_PORT", default=587)
EMAIL_SUBJECT_PREFIX = "[TTVDrops] "
EMAIL_TIMEOUT: int = env_int(key="EMAIL_TIMEOUT", default=10)
EMAIL_USE_LOCALTIME = True
EMAIL_USE_TLS: bool = env_bool(key="EMAIL_USE_TLS", default=True)
EMAIL_USE_SSL: bool = env_bool(key="EMAIL_USE_SSL", default=False)
SERVER_EMAIL: str | None = os.getenv(key="EMAIL_HOST_USER", default=None)

LOGIN_REDIRECT_URL = "/"
LOGIN_URL = "/accounts/login/"
LOGOUT_REDIRECT_URL = "/"

ACCOUNT_EMAIL_VERIFICATION = "none"
ACCOUNT_AUTHENTICATION_METHOD = "username"
ACCOUNT_EMAIL_REQUIRED = False

MEDIA_ROOT: Path = DATA_DIR / "media"
MEDIA_ROOT.mkdir(exist_ok=True)
MEDIA_URL = "/media/"

STATIC_ROOT: Path = DATA_DIR / "staticfiles"
STATIC_ROOT.mkdir(exist_ok=True)
STATIC_URL = "/static/"
STATICFILES_DIRS: list[Path] = [BASE_DIR / "static"]

TIME_ZONE = "UTC"
WSGI_APPLICATION = "config.wsgi.application"

TTVDROPS_PENDING_DIR: str = os.getenv("TTVDROPS_PENDING_DIR", "")

INTERNAL_IPS: list[str] = []
if DEBUG:
    INTERNAL_IPS = ["127.0.0.1", "localhost"]  # pyright: ignore[reportConstantRedefinition]

ALLOWED_HOSTS: list[str] = [".localhost", "127.0.0.1", "[::1]", "testserver"]
if not DEBUG:
    # Keep the legacy host allowed during the migration while old links and
    # feed GUIDs are redirected to ttvdrops.org.
    ALLOWED_HOSTS = [  # pyright: ignore[reportConstantRedefinition]
        "ttvdrops.org",
        "www.ttvdrops.org",
        "ttvdrops.lovinator.space",
    ]

LOGGING: dict[str, Any] = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"level": "DEBUG", "class": "logging.StreamHandler"}},
    "loggers": {
        "": {"handlers": ["console"], "level": "INFO", "propagate": True},
        "ttvdrops": {"handlers": ["console"], "level": "DEBUG", "propagate": False},
        "django": {"handlers": ["console"], "level": "INFO", "propagate": False},
        "django.utils.autoreload": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": True,
        },
    },
}

INSTALLED_APPS: list[str] = [
    # Django built-in apps
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.staticfiles",
    "django.contrib.postgres",
    # Internal apps
    "chzzk.apps.ChzzkConfig",
    "core.apps.CoreConfig",
    "facepunch.apps.FacepunchConfig",
    "overwatch.apps.OverwatchConfig",
    "publishers.apps.PublishersConfig",
    "kick.apps.KickConfig",
    "twitch.apps.TwitchConfig",
    "youtube.apps.YoutubeConfig",
    # Third-party apps
    "ninja",
    "django_celery_results",
    "django_celery_beat",
    "django_mcpz",
    "pghistory",
    "pgtrigger",
]

MIDDLEWARE: list[str] = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "publishers.middleware.ArchivePreviewMiddleware",
    "core.middleware.PageCacheMiddleware",
    "core.middleware.LinkHeadersMiddleware",
]


TEMPLATES: list[dict[str, Any]] = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "core.context_processors.base_url",
            ],
        },
    },
]


def configure_databases(*, base_dir: Path) -> dict[str, dict[str, Any]]:
    """Configure the Django database connection.

    Args:
        base_dir (Path): The base directory of the project.

    Returns:
        dict[str, dict[str, Any]]: The DATABASES setting for Django.
    """
    return {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": os.getenv("POSTGRES_DB", "ttvdrops"),
            "USER": os.getenv("POSTGRES_USER", "ttvdrops"),
            "PASSWORD": os.getenv("POSTGRES_PASSWORD", ""),
            "HOST": os.getenv("POSTGRES_HOST", "localhost"),
            "PORT": env_int("POSTGRES_PORT", 5432),
            "CONN_MAX_AGE": env_int("CONN_MAX_AGE", 60),
            "CONN_HEALTH_CHECKS": env_bool("CONN_HEALTH_CHECKS", default=True),
            "OPTIONS": {"connect_timeout": env_int("DB_CONNECT_TIMEOUT", 10)},
        },
    }


DATABASES: dict[str, dict[str, Any]] = configure_databases(base_dir=BASE_DIR)

if DEBUG or TESTING:
    INSTALLED_APPS.append("zeal")
    MIDDLEWARE.append("zeal.middleware.zeal_middleware")

if not TESTING:
    INSTALLED_APPS.append("debug_toolbar")
    MIDDLEWARE = [
        "debug_toolbar.middleware.DebugToolbarMiddleware",
        *MIDDLEWARE,
    ]

    if not DEBUG:
        sentry_sdk.init(
            dsn="https://1aa1ac672090fb795783de0e90a2b19f@o4505228040339456.ingest.us.sentry.io/4511055670738944",
            traces_sample_rate=1.0,
            profile_session_sample_rate=1.0,
            profile_lifecycle="trace",
        )

REDIS_URL_CACHE: str = os.getenv(
    key="REDIS_URL_CACHE",
    default="redis://localhost:6379/0",
)
REDIS_URL_CELERY: str = os.getenv(
    key="REDIS_URL_CELERY",
    default="redis://localhost:6379/1",
)

# Full-page response cache. Uses a dedicated Valkey/Redis instance with a
# volatile keyspace, so entries never need to survive a restart. Tests force it
# off so request/query-count assertions are deterministic; cache tests opt in
# with ``override_settings(PAGE_CACHE_ENABLED=True)``.
PAGE_CACHE_ENABLED: bool = not TESTING and env_bool(
    key="PAGE_CACHE_ENABLED",
    default=not DEBUG,
)
PAGE_CACHE_ALIAS: str = "default"
# Invalidate cached navigation and sitemaps that advertised the unfinished archive.
PAGE_CACHE_RELEASE: str = (
    f"{(os.getenv('GIT_SHA') or os.getenv('RELEASE') or 'dev')[:12]}-archives-preview"
)
PAGE_CACHE_GZIP: bool = env_bool(key="PAGE_CACHE_GZIP", default=True)
# Covers the largest export response (campaigns JSON, ~12 MB raw).
PAGE_CACHE_MAX_BODY: int = env_int(key="PAGE_CACHE_MAX_BODY", default=16 * 1024 * 1024)

if TESTING:
    CACHES: dict[str, dict[str, Any]] = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        },
    }
else:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": REDIS_URL_CACHE,
            "OPTIONS": {
                "socket_timeout": 1,
                "socket_connect_timeout": 1,
            },
        },
    }

CELERY_BROKER_URL: str = REDIS_URL_CELERY
CELERY_RESULT_BACKEND = "django-db"
CELERY_RESULT_EXTENDED = True
CELERY_BEAT_SCHEDULER = "django_celery_beat.schedulers:DatabaseScheduler"
CELERY_TASK_SOFT_TIME_LIMIT: int = 3600  # warn at 1 h
CELERY_TASK_TIME_LIMIT: int = 3900  # hard-kill at 1 h 5 min

CELERY_TASK_ROUTES: dict[str, dict[str, str]] = {
    "twitch.tasks.scan_pending_twitch_files": {"queue": "imports"},
    "twitch.tasks.import_twitch_file": {"queue": "imports"},
    "twitch.tasks.download_game_image": {"queue": "image-downloads"},
    "twitch.tasks.download_campaign_image": {"queue": "image-downloads"},
    "twitch.tasks.download_benefit_image": {"queue": "image-downloads"},
    "twitch.tasks.download_reward_campaign_image": {"queue": "image-downloads"},
    "twitch.tasks.download_all_images": {"queue": "image-downloads"},
    "twitch.tasks.import_chat_badges": {"queue": "api-fetches"},
    "twitch.tasks.backup_database": {"queue": "default"},
    "kick.tasks.import_kick_drops": {"queue": "api-fetches"},
    "kick.tasks.download_all_kick_images": {"queue": "image-downloads"},
    "chzzk.tasks.discover_chzzk_campaigns": {"queue": "api-fetches"},
    "chzzk.tasks.import_chzzk_campaign_task": {"queue": "imports"},
    "chzzk.tasks.download_all_chzzk_images": {"queue": "image-downloads"},
    "core.tasks.submit_indexnow_task": {"queue": "default"},
    "facepunch.tasks.capture_facepunch": {"queue": "api-fetches"},
    "facepunch.tasks.relink_facepunch": {"queue": "default"},
    "overwatch.tasks.capture_overwatch": {"queue": "api-fetches"},
    "overwatch.tasks.relink_overwatch": {"queue": "default"},
    "publishers.tasks.capture_publisher": {"queue": "api-fetches"},
    "publishers.tasks.relink_publishers": {"queue": "default"},
    "core.tasks.publish_bluesky_post": {"queue": "default"},
}

CELERY_BEAT_SCHEDULE: dict[str, Any] = {
    # Stagger the two sites and expire stale polls during worker downtime.
    "capture-facepunch-kick": {
        "task": "facepunch.tasks.capture_facepunch",
        "schedule": crontab(minute=6),
        "kwargs": {"platform": "kick"},
        "options": {"queue": "api-fetches", "expires": 1800},
    },
    "capture-facepunch-twitch": {
        "task": "facepunch.tasks.capture_facepunch",
        "schedule": crontab(minute=11),
        "kwargs": {"platform": "twitch"},
        "options": {"queue": "api-fetches", "expires": 1800},
    },
    "relink-facepunch": {
        "task": "facepunch.tasks.relink_facepunch",
        "schedule": crontab(minute=21, hour="*/6"),
        "options": {"queue": "default"},
    },
    "capture-overwatch": {
        "task": "overwatch.tasks.capture_overwatch",
        "schedule": crontab(minute=26),
        "options": {"queue": "api-fetches", "expires": 1800},
    },
    "relink-overwatch": {
        "task": "overwatch.tasks.relink_overwatch",
        "schedule": crontab(minute=36, hour="*/6"),
        "options": {"queue": "default"},
    },
    **{
        f"capture-publisher-{site}": {
            "task": "publishers.tasks.capture_publisher",
            "schedule": crontab(minute=(3 + index * 7) % 60, hour="*/6"),
            "kwargs": {"publisher": site.value},
            "options": {"queue": "api-fetches", "expires": 3600},
        }
        for index, site in enumerate(LIVE_PUBLISHERS)
    },
    "relink-publishers": {
        "task": "publishers.tasks.relink_publishers",
        "schedule": crontab(minute=42, hour="*/6"),
        "options": {"queue": "default"},
    },
    # Scan for new Twitch JSON drops every 10 seconds.
    "scan-pending-twitch-files": {
        "task": "twitch.tasks.scan_pending_twitch_files",
        "schedule": 10.0,
        "options": {"queue": "imports"},
    },
    # Import Kick drops from the API (:01, :16, :31, :46 each hour).
    "import-kick-drops": {
        "task": "kick.tasks.import_kick_drops",
        "schedule": crontab(minute="1,16,31,46"),
        "options": {"queue": "api-fetches"},
    },
    # Backup database nightly at 02:15.
    "backup-database": {
        "task": "twitch.tasks.backup_database",
        "schedule": crontab(hour=2, minute=15),
        "options": {"queue": "default"},
    },
    # Discover new Chzzk campaigns every hour at minute 0.
    "discover-chzzk-campaigns": {
        "task": "chzzk.tasks.discover_chzzk_campaigns",
        "schedule": crontab(minute=0, hour="*"),
        "options": {"queue": "api-fetches"},
    },
    # Weekly full image refresh (Sunday 04:00 UTC).
    "download-all-images-weekly": {
        "task": "twitch.tasks.download_all_images",
        "schedule": crontab(hour=4, minute=0, day_of_week=0),
        "options": {"queue": "image-downloads"},
    },
    # Weekly Chzzk image refresh (Sunday 04:10 UTC).
    "download-chzzk-images-weekly": {
        "task": "chzzk.tasks.download_all_chzzk_images",
        "schedule": crontab(hour=4, minute=10, day_of_week=0),
        "kwargs": {"force": True},
        "options": {"queue": "image-downloads"},
    },
    # Weekly Kick reward image refresh (Sunday 04:20 UTC).
    "download-kick-images-weekly": {
        "task": "kick.tasks.download_all_kick_images",
        "schedule": crontab(hour=4, minute=20, day_of_week=0),
        "kwargs": {"force": True},
        "options": {"queue": "image-downloads"},
    },
    # Weekly chat badge refresh (Sunday 03:00 UTC).
    "import-chat-badges-weekly": {
        "task": "twitch.tasks.import_chat_badges",
        "schedule": crontab(hour=3, minute=0, day_of_week=0),
        "options": {"queue": "api-fetches"},
    },
}

# Define BASE_URL for dynamic URL generation
BASE_URL: str = "https://ttvdrops.org"
# Allow overriding BASE_URL in tests via environment when needed
BASE_URL = os.getenv("BASE_URL", BASE_URL)

# Optional: URL of the IndexNow key file, e.g. https://ttvdrops.org/<key>.txt.
# Leave this empty to skip automatic IndexNow submissions.
INDEXNOW_API_KEY_LOCATION: str = os.getenv("INDEXNOW_API_KEY_LOCATION", "").strip()

# Legacy origin used ONLY for stable RSS/Atom item and feed identifiers.
# Feed readers deduplicate by GUID/<id>; changing this origin would make every
# existing item look new and notify subscribers again. Do not update this when
# the public site URL changes.
FEED_ID_BASE_URL: str = "https://ttvdrops.lovinator.space"

# Bluesky / AT Protocol posting
BLUESKY_ENABLED: bool = env_bool(key="BLUESKY_ENABLED", default=False)
BLUESKY_HANDLE: str = os.getenv("BLUESKY_HANDLE", "")
BLUESKY_APP_PASSWORD: str = os.getenv("BLUESKY_APP_PASSWORD", "")
BLUESKY_SERVICE_URL: str = os.getenv(
    "BLUESKY_SERVICE_URL",
    "https://bsky.social",
).rstrip("/")
