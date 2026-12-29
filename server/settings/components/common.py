"""
Django settings for server project.

For more information on this file, see
https://docs.djangoproject.com/en/4.2/topics/settings/

For the full list of settings and their config, see
https://docs.djangoproject.com/en/4.2/ref/settings/
"""

import os
import subprocess
from typing import Any

from django_countries.data import COUNTRIES

# Set the environment variables - fix boto3 issue when uploading file
# https://stackoverflow.com/questions/79375793/s3uploadfailederror-due-to-missingcontentlength-when-calling-putobject-in-mlflow
os.environ["AWS_REQUEST_CHECKSUM_CALCULATION"] = "when_required"
os.environ["AWS_RESPONSE_CHECKSUM_VALIDATION"] = "when_required"


from corsheaders.defaults import default_headers
from hut_services import SERVICES

from django.utils.translation import gettext_lazy as _

from server.settings.components import BASE_DIR, config

try:
    from hut_services_private import SERVICES as PRIVATE_SERVICES
except ImportError:
    # The optional private services package is absent (e.g. plain
    # `uv sync` without the `private` extra): no private services.
    PRIVATE_SERVICES: dict[str, Any] = {}

if PRIVATE_SERVICES:
    SERVICES.update(PRIVATE_SERVICES)  # type: ignore pyright

# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/4.2/howto/deployment/checklist/

SECRET_KEY = config("DJANGO_SECRET_KEY", "NotSet")


# Git version/hash for cache busting and version tracking
def _get_git_hash() -> str:
    """Get git full hash from env var or git command (dev mode only)."""
    # First try environment variable (for production/docker)
    git_hash = config("GIT_HASH", default=None)
    if git_hash:
        return git_hash

    # In development, try to get from git if available
    # This requires DEBUG to be set, but we check if we're likely in dev mode
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=BASE_DIR,
            capture_output=True,
            text=True,
            timeout=1,
            check=True,
        )
        return result.stdout.strip()
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        # Git not available or not a git repo
        return "unknown"


GIT_HASH = _get_git_hash()


def get_git_short_hash() -> str:
    """Get git short hash (first 7 characters of full hash)."""
    if GIT_HASH and GIT_HASH != "unknown":
        return GIT_HASH[:7]
    return "unknown"


def get_git_long_hash() -> str:
    """Get git full hash."""
    return GIT_HASH


# Build timestamp for version tracking
def _get_build_timestamp() -> str:
    """Get build timestamp from env var or current time."""
    from datetime import datetime

    # First try environment variable (for production/docker)
    build_timestamp = config("BUILD_TIMESTAMP", default=None)
    if build_timestamp:
        return build_timestamp

    # In development, use current timestamp
    return datetime.now().isoformat()


BUILD_TIMESTAMP = _get_build_timestamp()

DJANGO_TRUSTED_DOMAINS = (
    [d.strip() for d in config("DJANGO_TRUSTED_DOMAINS").split(",")]
    if config("DJANGO_TRUSTED_DOMAINS", "")
    else []
)
FRONTEND_DOMAIN = (
    config("FRONTEND_DOMAIN")
    if config("FRONTEND_DOMAIN", None)
    else "http://localhost:9000"
)

# This backend's own public base URL — used to build absolute asset
# URLs when no request is in scope (the og helpers fall back to it;
# with a request they use build_absolute_uri instead).
BACKEND_DOMAIN = (
    config("BACKEND_DOMAIN")
    if config("BACKEND_DOMAIN", None)
    else "http://localhost:8000"
)

DJANGO_ADMIN_URL = (
    config("DJANGO_ADMIN_URL")
    if config("DJANGO_ADMIN_URL", None)
    else "http://localhost:8000"
)

# Frontend URL pattern for place pages (used by sitemap/meta URLs).
PLACE_URL_PATTERN = config("PLACE_URL_PATTERN", "place/{slug}")
# Places in the sitemap are opt-in: the frontend place routes do not
# exist yet — flip to "1" once they ship (also requires name+description
# per place, see server/apps/api/sitemap.py).
WODORE_SEO_PLACE_SITEMAP = config("WODORE_SEO_PLACE_SITEMAP", False, cast=bool)

# Application definition:

INSTALLED_APPS: tuple[str, ...] = (
    # dmr (django-modern-rest): templates/static for the OpenAPI UI views
    "dmr",
    # my server core:
    "server.core.apps.CoreConfig",
    # my apps:
    "server.apps.manager",
    "server.apps.main",
    "server.apps.apiversions",
    "server.apps.meta_image_field",
    "server.apps.images",
    "server.apps.visits",
    "server.apps.symbols",
    "server.apps.organizations",
    "server.apps.licenses",
    "server.apps.contacts",
    "server.apps.feedbacks",
    "server.apps.owners",
    "server.apps.parties",
    "server.apps.categories",
    "server.apps.translations",
    "server.apps.huts",
    "server.apps.availability",
    "server.apps.basemaps",
    "server.apps.envvars",
    "server.apps.meteo",
    "server.apps.external_geonames",
    "server.apps.geometries",
    "server.apps.external_links",
    "server.apps.reviews",
    "server.apps.api",
    "server.apps.accounts",  # custom user model (email identity) — must always be installed
    # Extension:
    "psqlextra",  # https://django-postgres-extra.readthedocs.io/
    "pgtrigger",  # https://django-pgtrigger.readthedocs.io/
    "colorfield",
    "jsoneditor",
    "modeltrans",
    "django_jsonform",
    "jsonsuit.apps.JSONSuitConfig",  # https://github.com/tooreht/django-jsonsuit
    "django_countries",
    "computedfields",  # https://github.com/netzkolchose/django-computedfields
    "django_extensions",  # https://django-extensions.readthedocs.io/
    "corsheaders",  # https://github.com/adamchainz/django-cors-headers
    # "leaflet",  # https://django-leaflet.readthedocs.io/en/latest/index.html
    # Default django apps:
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "whitenoise.runserver_nostatic",  # serve also in dev mode with whitenoise
    "django.contrib.staticfiles",
    # cloudinary_storage needs to be before django.contrib.staticfiles if used for static files as well!
    # "cloudinary_storage",  # https://pypi.org/project/django-cloudinary-storage/
    # "cloudinary",
    "django.contrib.gis",
    "django.contrib.postgres",
    # django-admin:
    # "admin_volt.apps.AdminVoltConfig",  # https://github.com/app-generator/django-admin-volt
    # "grappelli",  # https://django-grappelli.readthedocs.io/en/latest/
    # "admin_interface",  # https://github.com/fabiocaccamo/django-admin-interface
    "unfold",  # https://github.com/unfoldadmin/django-unfold
    "unfold.contrib.filters",  # optional, if special filters are needed
    "unfold.contrib.forms",  # optional, if special form elements are needed
    "unfold.contrib.inlines",  # optional, if special inlines are needed
    # "unfold.contrib.import_export",  # optional, if django-import-export package is used
    # "unfold.contrib.guardian",  # optional, if django-guardian package is used
    # "unfold.contrib.simple_history",  # optional, if django-simple-history package is used
    "django.contrib.admin",
    "django.contrib.admindocs",
    # Task runner:
    "django_q",  # https://github.com/django-q2/django-q2
    "django_admin_runner",  # https://github.com/burgdev/django-admin-runner
    # Security:
    "axes",
    "csp",
    # Health checks:
    # You may want to enable other checks as well,
    # see: https://github.com/KristianOellegaard/django-health-check
    "health_check",
    "django_cleanup.apps.CleanupConfig",  # https://pypi.org/project/django-cleanup/
)

MIDDLEWARE: tuple[str, ...] = (
    # Environment identification header:
    "server.middleware.headers.EnvironmentHeadersMiddleware",
    # LLM entry-point documents are language-fixed per URL — strip the
    # Vary header LocaleMiddleware (below) would stamp on them so the
    # CDN can cache them per URL (see server/middleware/headers.py).
    "server.middleware.headers.LlmsTxtCacheMiddleware",
    # Logging:
    "server.settings.components.logging.LoggingContextVarsMiddleware",
    # Public API (/v1) CDN cache policy: auth-state-aware CORS wildcard +
    # Cache-Control. Registered BEFORE CorsMiddleware (outer in the
    # response phase, like LlmsTxtCacheMiddleware above) so it runs after
    # corsheaders and can replace its per-origin Access-Control-Allow-
    # Origin with `*` for anonymous reads — corsheaders overwrites ACAO
    # unconditionally, so a position below it would be clobbered
    # (see server/middleware/headers.py).
    "server.middleware.headers.ApiCdnCacheMiddleware",
    # Cross-Origin Resource Sharing (CORS)
    "corsheaders.middleware.CorsMiddleware",
    # API contract versioning (must sit inside CORS so its 400/410
    # responses keep CORS headers; design.md D5.4)
    "server.apps.apiversions.middleware.ApiVersionMiddleware",
    # Content Security Policy:
    "csp.middleware.CSPMiddleware",
    # Django:
    "django.middleware.security.SecurityMiddleware",
    # Whitenoise
    "whitenoise.middleware.WhiteNoiseMiddleware",
    # django-permissions-policy
    "django_permissions_policy.PermissionsPolicyMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    # Login
    # "mozilla_django_oidc.middleware.SessionRefresh", # added in the environment files
    # Axes:
    "axes.middleware.AxesMiddleware",
    # Django HTTP Referrer Policy:
    "django_http_referrer_policy.middleware.ReferrerPolicyMiddleware",
)


CORS_ALLOW_HEADERS = [*default_headers, "access-control-allow-origin", "Api-Version"]
# Version/lifecycle headers must be readable by browser (Capacitor/WebView) clients:
CORS_EXPOSE_HEADERS = ("Api-Version", "Deprecation", "Sunset", "Link")

ROOT_URLCONF = "server.urls"

WSGI_APPLICATION = "server.wsgi.application"


# Database
# https://docs.djangoproject.com/en/4.2/ref/settings/#databases

DATABASES = {
    "default": {
        "ENGINE": "psqlextra.backend",  # django-postgres-extra backend (wraps PostGIS)
        "NAME": config("POSTGRES_DB", ""),
        "USER": config("POSTGRES_USER", ""),
        "PASSWORD": config("POSTGRES_PASSWORD", ""),
        "HOST": config("DJANGO_DATABASE_HOST", ""),
        "PORT": config("DJANGO_DATABASE_PORT", cast=int, default=0),
        "CONN_MAX_AGE": config("CONN_MAX_AGE", cast=int, default=60),
        "OPTIONS": {
            "connect_timeout": 10,
            "options": "-c statement_timeout=15000ms",
        },
    },
}

# Async-mode database pooling (PoC, env-gated; openspec: async-api-staging).
#
# Django's guidance for ASGI: disable per-connection persistence
# (CONN_MAX_AGE) and use the backend's connection pool instead, sized to
# the target in-flight query concurrency (each bridged request worker
# thread checks a connection out of the pool). Requires psycopg[pool].
if config("POSTGRES_POOL", cast=bool, default=False):
    DATABASES["default"].update(
        {
            "CONN_MAX_AGE": 0,
            "OPTIONS": {
                **DATABASES["default"]["OPTIONS"],
                # psycopg_pool ConnectionPool kwargs (Django passes this
                # dict as **pool_options; "pool": True would use defaults,
                # which start at min_size=4).
                "pool": {
                    "min_size": 2,
                    "max_size": config("POSTGRES_POOL_SIZE", cast=int, default=10),
                    # Wall-clock budget for one pool checkout. Keep it below
                    # the k8s readiness deadline so an exhausted pool yields
                    # a fast, loggable failure instead of psycopg-pool's
                    # default 30s hang (2026-10-05 staging wedge).
                    "timeout": config(
                        "POSTGRES_POOL_TIMEOUT", cast=float, default=30.0
                    ),
                },
            },
        }
    )

# Configure django-postgres-extra to wrap PostGIS backend
POSTGRES_EXTRA_DB_BACKEND_BASE = "django.contrib.gis.db.backends.postgis"

DEFAULT_FILE_STORAGE = "django.core.files.storage.FileSystemStorage"
if config("AWS_ACCESS_KEY_ID", ""):
    DEFAULT_FILE_STORAGE = "storages.backends.s3boto3.S3Boto3Storage"
    # AWS_S3_CUSTOM_DOMAIN = config("AWS_S3_CUSTOM_DOMAIN")
    AWS_S3_ENDPOINT_URL = (
        config("AWS_S3_ENDPOINT_URL")
        if config("AWS_S3_ENDPOINT_URL", "")
        else f"https://{config('AWS_S3_CUSTOM_DOMAIN')}"
    )
    AWS_ACCESS_KEY_ID = config("AWS_ACCESS_KEY_ID")
    AWS_SECRET_ACCESS_KEY = config("AWS_SECRET_ACCESS_KEY")
    AWS_STORAGE_BUCKET_NAME = config("AWS_STORAGE_BUCKET_NAME")
    AWS_S3_ADDRESSING_STYLE = "path"
    AWS_S3_REGION_NAME = config("AWS_S3_REGION_NAME")
    AWS_S3_SECURE_URLS = True
    AWS_S3_USE_SSL = True
    AWS_QUERYSTRING_AUTH = False
    AWS_S3_FILE_OVERWRITE = False  # Overwrite files with same name
    AWS_DEFAULT_ACL = "public-read"  # Recommended with rclone proxy
    AWS_QUERYSTRING_EXPIRE = 3600 * 24 * 7  # max 7 days
    AWS_S3_SIGNATURE_VERSION = "s3v4"


STORAGES = {
    "default": {
        "BACKEND": DEFAULT_FILE_STORAGE,
    },
    "staticfiles": {
        # "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
        "BACKEND": "whitenoise.storage.CompressedStaticFilesStorage",
    },
}

# Internationalization
# https://docs.djangoproject.com/en/4.2/topics/i18n/

# LANGUAGE_CODE is the language of the BASE (non-suffixed) model
# columns — the master data is German. Many data paths (translation
# service, imports, the tiles SQL function, the i18n field descriptors)
# route by it; changing it requires a data migration. Do not touch.
LANGUAGE_CODE = "de"

# DEFAULT_LANG is the default REQUEST language: the default of every
# API `lang` parameter and the language of the bare (unprefixed)
# frontend URL, which canonicalizes to this language's prefixed route.
# Every language in LANGUAGES has a locale-prefixed route — those are
# the indexed URLs (see apps/api/sitemap.py and the frontend's njs
# edge).
DEFAULT_LANG = "en"

# USE_I18N = True
USE_I18N = True

LANGUAGES = (
    ("de", _("German")),
    ("en", _("English")),
    ("fr", _("French")),
    ("it", _("Italian")),
)

LANGUAGE_CODES = [lang[0] for lang in LANGUAGES]
LOCALE_PATHS = ("locale/",)

USE_TZ = True
# TIME_ZONE = 'UTC'
TIME_ZONE = "Europe/Zurich"

MODELTRANS_FALLBACK = {
    "default": (LANGUAGE_CODE,),
    "de": ("en", "fr"),
    "en": ("de", "fr"),
    "it": ("fr", "de", "en"),
    "fr": ("it", "de", "en"),
}

# LLM field translations (`app update_translations` and the admin translate
# button). Any OpenAI-compatible chat-completions endpoint works, e.g. the
# z.ai *general* API (https://api.z.ai/api/paas/v4) with a GLM model, OpenAI,
# or a local server (Ollama: http://localhost:11434/v1).
# Note: the z.ai GLM *Coding Plan* endpoint must not be used here - its terms
# restrict usage to supported coding tools.
TRANSLATION_API_BASE_URL = config("TRANSLATION_API_BASE_URL", "")
TRANSLATION_API_KEY = config("TRANSLATION_API_KEY", "")
TRANSLATION_MODEL = config("TRANSLATION_MODEL", "")
TRANSLATION_API_TIMEOUT = config("TRANSLATION_API_TIMEOUT", 120, cast=int)
# Hut descriptions scored below this LLM quality (1-10) move `done` huts
# back to `rework` (see `app assess_descriptions`).
TRANSLATION_QUALITY_REVIEW_THRESHOLD = config(
    "TRANSLATION_QUALITY_REVIEW_THRESHOLD", 5, cast=int
)

# Use all countries from django-countries package
# This ensures the GeoPlace.country_code constraint accepts all valid ISO 3166-1 alpha-2 codes

COUNTRIES_ONLY = list(COUNTRIES.keys())


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/4.2/howto/static-files/

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR.joinpath("static")

STATICFILES_FINDERS = (
    "django.contrib.staticfiles.finders.FileSystemFinder",
    "django.contrib.staticfiles.finders.AppDirectoriesFinder",
)

# https://github.com/cshum/imagor
IMAGOR_URL = config("IMAGOR_URL", "")
IMAGOR_KEY = config("IMAGOR_KEY", None)

# Martin vector tile server
MARTIN_TILE_URL = config("MARTIN_TILE_URL", "http://localhost:8075")
# Transitland v2 tiles API key: `martin_sync` resolves it through the env
# registry into the generated martin_sync/config/martin.yaml as the
# `apikey` header of the `transitland_stops` passthrough source (never a
# client-visible URL). Empty = the upstream answers 401 (tiles 503).
TRANSITLAND_API_KEY = config("TRANSITLAND_API_KEY", "")

# Geo image providers: overall wall-clock budget for one provider
# fan-out and per-provider outbound HTTP timeout (seconds). P0 2026-10-05:
# 30s provider timeouts and no overall budget let one cold fan-out hold
# requests (and their pooled DB connections) for 30-60s+, until upstream
# cancellation leaked psycopg pool checkouts and killed pod readiness.
# Stragglers are cancelled at the budget deadline; partial results serve
# the request. Set IMAGES_FANOUT_BUDGET_SECONDS <= 0 to disable the budget.
IMAGES_FANOUT_BUDGET_SECONDS = config("IMAGES_FANOUT_BUDGET_SECONDS", 10.0, cast=float)
IMAGES_PROVIDER_HTTP_TIMEOUT_SECONDS = config(
    "IMAGES_PROVIDER_HTTP_TIMEOUT_SECONDS", 10.0, cast=float
)
# Templates
# https://docs.djangoproject.com/en/4.2/ref/templates/api

TEMPLATES = [
    {
        "APP_DIRS": True,
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [
            # Contains plain text templates, like `robots.txt`:
            BASE_DIR.joinpath("server", "templates"),
        ],
        "OPTIONS": {
            "context_processors": [
                # Default template context processors:
                "django.contrib.auth.context_processors.auth",
                "django.template.context_processors.debug",
                "django.template.context_processors.i18n",
                "django.template.context_processors.media",
                "django.contrib.messages.context_processors.messages",
                "django.template.context_processors.request",
                # grappelli
                # "django.template.context_processors.request",
            ],
        },
    }
]


# Media files
# Media root dir is commonly changed in production
# (see development.py and production.py).
# https://docs.djangoproject.com/en/4.2/topics/files/

MEDIA_URL = str(config("MEDIA_URL", "/media/"))
MEDIA_ROOT = config("MEDIA_ROOT", BASE_DIR.joinpath(MEDIA_URL.strip("/")))
IMAGOR_MEDIA_URL = str(
    config("IMAGOR_MEDIA_URL", MEDIA_URL)
)  # imagor can use a different "base", e.g. `wd/path-to-file` instead of `media/path-to-file`


# Django authentication system
# https://docs.djangoproject.com/en/4.2/topics/auth/

# Email-identity custom user (spec: account-management).
AUTH_USER_MODEL = "accounts.User"

AUTHENTICATION_BACKENDS = (
    "axes.backends.AxesBackend",
    "django.contrib.auth.backends.ModelBackend",
    # allauth backend is appended by components/registry.py when OIDC_ENABLED
)

PASSWORD_HASHERS = [
    # Argon2id with OWASP-grade cost (Django's default memory_cost is 512 KiB
    # - far below the ~19 MiB floor); see server/apps/accounts/password_hashers.py
    "server.apps.accounts.password_hashers.TunedArgon2PasswordHasher",
    "django.contrib.auth.hashers.Argon2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2SHA1PasswordHasher",
    "django.contrib.auth.hashers.BCryptSHA256PasswordHasher",
]


# Security
# https://docs.djangoproject.com/en/4.2/topics/security/

# is overwritten for dev in enviroment
SESSION_COOKIE_SECURE = True
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# Session settings
# https://docs.djangoproject.com/en/4.2/ref/settings/#sessions
SESSION_COOKIE_AGE = 60 * 60 * 24 * 7  # 7 days (in seconds)
SESSION_SAVE_EVERY_REQUEST = True  # Extend session on every request
SESSION_COOKIE_HTTPONLY = True  # Prevent JavaScript access to session cookie


CSRF_COOKIE_HTTPONLY = True
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_BROWSER_XSS_FILTER = True

# X_FRAME_OPTIONS = "DENY"
X_FRAME_OPTIONS = "SAMEORIGIN"  # django-admin-interface
SILENCED_SYSTEM_CHECKS = ["security.W019"]  # django-admin-interface

# https://github.com/DmytroLitvinov/django-http-referrer-policy
# https://developer.mozilla.org/en-US/docs/Web/HTTP/Headers/Referrer-Policy
REFERRER_POLICY = "same-origin"

# https://github.com/adamchainz/django-permissions-policy#setting
PERMISSIONS_POLICY: dict[str, str | list[str]] = {}


# Timeouts
# https://docs.djangoproject.com/en/4.2/ref/settings/#std:setting-EMAIL_TIMEOUT

EMAIL_TIMEOUT = 5


# Default primary key field type
# https://docs.djangoproject.com/en/4.2/ref/settings/#default-auto-field
DEFAULT_AUTO_FIELD = "django.db.models.AutoField"


JSONSUIT_WIDGET_THEME = "tomorrow"

# Translations

DEEPL_KEY = config("DEEPL_KEY", None)


# Availability Tracking Settings
# Configuration for hut availability update priorities and intervals

AVAILABILITY_UPDATE_SETTINGS = {
    # Time intervals (in minutes) for different priority levels
    "HIGH_PRIORITY_MINUTES": config(
        "AVAILABILITY_HIGH_PRIORITY_MINUTES", cast=int, default=30
    ),
    "MEDIUM_PRIORITY_MINUTES": config(
        "AVAILABILITY_MEDIUM_PRIORITY_MINUTES", cast=int, default=180
    ),  # 3 hours
    "LOW_PRIORITY_MINUTES": config(
        "AVAILABILITY_LOW_PRIORITY_MINUTES", cast=int, default=1440
    ),  # 24 hours
    "INACTIVE_PRIORITY_MINUTES": config(
        "AVAILABILITY_INACTIVE_PRIORITY_MINUTES", cast=int, default=10080
    ),  # 7 days
    # Date range for priority-based selection (days)
    "NEXT_DAYS": config("AVAILABILITY_NEXT_DAYS", cast=int, default=14),
}


# Bot/User-Agent Settings
# Configuration for external API requests

BOT_AGENT = config(
    "BOT_AGENT", default="WodoreBackendBot/1.0 (+https://wodore.com; info@wodore.com)"
)

# Hut Categories Settings
# Configuration for hut type categories

# Category parent for hut types
# Format: "parent.child" or "root_slug"
# This defines where hut categories (hut, bivouac, etc.) are located in the category hierarchy
# Note: The migration creates "accommodation" at root level, not "map.accommodation"
HUTS_CATEGORY_PARENT = config("HUTS_CATEGORY_PARENT", default="accommodation")


# Django-Q2 — ORM broker (no external services)
# https://django-q2.readthedocs.io/
# Pattern from the django-admin-runner q2 example
# (examples/unfold_django_q2/settings.py).
Q_CLUSTER: dict[str, Any] = {
    "name": "DJANGORM",
    "orm": "default",
    # Missed schedule slots while the cluster was down are NOT replayed:
    # each schedule runs once at the next opportunity instead of catching
    # up every missed slot in a burst ("only one task runs").
    "catch_up": False,
    # retry must exceed timeout, or q2 re-delivers tasks before they
    # finish (and re-runs commands).
    "retry": 90000,  # 25 h > timeout
    # django-q2 SIGKILLs workers whose task exceeds this limit — the task
    # row then needs a Force Stop to be finalized. Keep it well above the
    # longest command you run (update_availability can take hours).
    "timeout": 86400,  # 24 h
    "poll": 2,
    "max_attempts": 1,
    # Task-failure bridge to the Sentry SDK (openspec: add-error-tracking):
    # q2 swallows worker exceptions (stored as string results, no ERROR
    # log), so without this the SDK never sees them. Loads the in-repo
    # reporter registered under the `djangoq.errorreporters` entry point
    # (server.core.q2_sentry); inert without SENTRY_DSN.
    "error_reporter": {"wodore-sentry": {}},
    # Worker processes per qcluster — keep low: tasks are long-running and
    # heavy. Defaults to node CPU count if unset (too many on a VPS), so set
    # it explicitly (burginfra: WD_QCLUSTER_WORKERS -> Q_CLUSTER_WORKERS).
    "workers": config("Q_CLUSTER_WORKERS", cast=int, default=3),
    # Replace a worker process after it has processed this many tasks:
    # workers never return their peak memory (Python arenas + copy-on-write
    # divergence after heavy commands like update_availability), so
    # recycling bounds the qcluster's memory growth.
    "recycle": 5,
    # Shared (database) cache so the sentinel's cluster status is visible
    # to the web/admin processes (see components/caches.py, "shared").
    "cache": "shared",
}

# django-admin-runner backend
ADMIN_RUNNER_BACKEND = "django-q2"
