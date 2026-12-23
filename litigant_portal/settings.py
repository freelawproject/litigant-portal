import logging
import os
from pathlib import Path
from urllib.parse import urlsplit

import sentry_sdk
from django.core.exceptions import ImproperlyConfigured
from django.core.management.utils import get_random_secret_key
from django.utils.csp import CSP

from litigant_portal.app.features import parse_deployment_env, parse_pilot
from litigant_portal.sentry import sentry_options

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
BEDROCK_API_KEY = os.environ.get("AWS_BEARER_TOKEN_BEDROCK", "")
AWS_REGION = os.environ.get("AWS_REGION", "").strip() or "us-east-1"
BEDROCK_ALLOWED_GEOGRAPHY = (
    os.environ.get("BEDROCK_ALLOWED_GEOGRAPHY", "").strip().upper() or "US"
)

DEBUG = os.environ.get("DEBUG", "false").lower() == "true"

# Deployment environment (dev, qa, prod) and the court pilot marker. Together
# they decide which tester tools show; app/features.py holds the tiers.
# Unset or unknown falls closed to prod, so local dev sets
# DEPLOYMENT_ENV=dev itself.
DEPLOYMENT_ENV = parse_deployment_env(os.environ.get("DEPLOYMENT_ENV"))
PILOT = parse_pilot(os.environ.get("PILOT"))

# Where a pilot's Feedback link sends mail. Court partners mostly have no
# GitHub account, so pilots get email; dev and QA keep the GitHub link.
# `or`, not a default: compose passes an unset variable through as blank.
FEEDBACK_EMAIL = os.environ.get("FEEDBACK_EMAIL") or "LpFeedback@free.law"

# Provenance of the running build, shown in the dev/QA header so testers can
# tell which deploy they are looking at. All three are baked in at image build
# and empty on a local bind mount, where the working tree may carry uncommitted
# edits that no commit or build time honestly describes.
GIT_SHA = os.environ.get("GIT_SHA", "unknown")
GIT_BRANCH = os.environ.get("GIT_BRANCH", "")
APP_BUILD_TIME = os.environ.get("BUILD_TIME", "")

# Error reporting. Off without a DSN; litigant_portal/sentry.py strips
# every event down to the error type, code locations and route.
SENTRY_DSN = os.environ.get("SENTRY_DSN", "").strip()
SENTRY_ENVIRONMENT = (
    os.environ.get("SENTRY_ENVIRONMENT", "").strip() or DEPLOYMENT_ENV
)
if SENTRY_DSN:
    sentry_sdk.init(
        **sentry_options(
            dsn=SENTRY_DSN, environment=SENTRY_ENVIRONMENT, release=GIT_SHA
        )
    )

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {
        "lp_observe": {
            "()": "litigant_portal.lp_logger.TargetFilter",
            "target": "observe",
        },
        "lp_analytics": {
            "()": "litigant_portal.lp_logger.TargetFilter",
            "target": "analytics",
        },
    },
    "formatters": {
        "lp_json": {"()": "litigant_portal.lp_logger.JSONFormatter"},
    },
    "handlers": {
        "lp_stdout": {
            "class": "litigant_portal.lp_logger.SafeStreamHandler",
            "stream": "ext://sys.stdout",
            "formatter": "lp_json",
        },
        "lp_observe": {
            "class": "litigant_portal.lp_logger.ExampleTargetHandler",
            "formatter": "lp_json",
            "filters": ["lp_observe"],
        },
        "lp_analytics": {
            "class": "litigant_portal.lp_logger.ExampleTargetHandler",
            "formatter": "lp_json",
            "filters": ["lp_analytics"],
        },
    },
    "loggers": {
        "litigant_portal.lp_logger": {
            "handlers": ["lp_stdout", "lp_observe", "lp_analytics"],
            "level": "DEBUG" if DEBUG else "INFO",
            "propagate": False,
        },
    },
}

SECRET_KEY = os.environ.get("SECRET_KEY", "")
if not SECRET_KEY.strip():
    if not DEBUG:
        raise ImproperlyConfigured("SECRET_KEY must be set when DEBUG is off")
    SECRET_KEY = get_random_secret_key()
# Encrypts two-factor secrets. Its own key, so SECRET_KEY can change
# without it. Old keys, comma separated, still read what they encrypted.
TWO_FACTOR_KEY = os.environ.get("TWO_FACTOR_KEY", "").strip() or SECRET_KEY
TWO_FACTOR_KEY_FALLBACKS = [
    key.strip()
    for key in os.environ.get("TWO_FACTOR_KEY_FALLBACKS", "").split(",")
    if key.strip()
]

# Temporary site-wide password gate; empty disables it. See
# SitePasswordMiddleware.
SITE_PASSWORD = os.environ.get("SITE_PASSWORD", "")

# Set only where CloudFront is the one way in (see client_ip.py).
TRUST_CLOUDFRONT_VIEWER_ADDRESS = (
    os.environ.get("TRUST_CLOUDFRONT_VIEWER_ADDRESS", "false").lower()
    == "true"
)

ALLOWED_HOSTS = [
    h.strip()
    for h in os.environ.get("ALLOWED_HOSTS", "").split(",")
    if h.strip()
] or (["localhost", "127.0.0.1", "0.0.0.0"] if DEBUG else [])

# The QA deployment always serves this hostname, and CSRF_TRUSTED_ORIGINS below
# already hardcodes it. Extra hosts still come from the environment.
if DEPLOYMENT_ENV == "qa" and "qa.litigantportal.com" not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append("qa.litigantportal.com")


INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Third-party apps
    "allauth",
    "allauth.account",
    "allauth.mfa",
    "allauth.socialaccount",
    "django_cotton",
    "django_linear_migrations",
    "heroicons",
    "procrastinate.contrib.django",
    # Local apps
    "litigant_portal.app",
]

PROCRASTINATE_IMPORT_PATHS = ["litigant_portal.workers.tasks"]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "litigant_portal.app.middleware.NoStoreMiddleware",
    "django.middleware.csp.ContentSecurityPolicyMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "litigant_portal.app.middleware.SitePasswordMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "litigant_portal.app.middleware.StaffTwoFactorMiddleware",
    "litigant_portal.app.middleware.AnonymousSessionKeyMiddleware",
    "litigant_portal.app.middleware.IdentityMiddleware",
    "litigant_portal.app.middleware.ASGIStreamingMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "litigant_portal.app.middleware.AnonymousSessionTimeoutMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "allauth.account.middleware.AccountMiddleware",
    "litigant_portal.app.middleware.PoolTimeoutMiddleware",
    "django_ratelimit.middleware.RatelimitMiddleware",
]

# Turns a tripped @ratelimit into a JSON 429 (see views/utils.py). The site
# gate renders its own 429 page.
RATELIMIT_VIEW = "litigant_portal.app.views.utils.ratelimited"

# key="ip" counts the visitor's address, not the proxy's (see client_ip.py).
RATELIMIT_IP_META_KEY = "litigant_portal.app.client_ip.get_client_ip"

ROOT_URLCONF = "litigant_portal.app.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "app" / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "litigant_portal.app.context_processors.toast_messages",
                "litigant_portal.app.context_processors.app_meta",
                "litigant_portal.app.context_processors.court_branding",
            ],
            "builtins": [
                "django_cotton.templatetags.cotton",
            ],
        },
    },
]

# Database
DATABASES: dict[str, dict[str, object]] = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.environ.get("POSTGRES_DB", "litigant_portal"),
        "USER": os.environ.get("POSTGRES_USER", "postgres"),
        "PASSWORD": os.environ.get("POSTGRES_PASSWORD"),
        "HOST": os.environ.get("POSTGRES_HOST", "localhost"),
        "PORT": os.environ.get("POSTGRES_PORT", "5432"),
    }
}

if os.environ.get("LP_WEB_PROCESS") == "1":
    pool_size = os.environ.get("POSTGRES_POOL_MAX_SIZE", "12")
    if not pool_size.isdecimal() or int(pool_size) < 1:
        raise ImproperlyConfigured(
            "POSTGRES_POOL_MAX_SIZE must be a positive integer"
        )
    DATABASES["default"].update(
        CONN_MAX_AGE=0,
        CONN_HEALTH_CHECKS=True,
        OPTIONS={
            "pool": {"min_size": 0, "max_size": int(pool_size), "timeout": 3}
        },
    )

REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": REDIS_URL,
    }
}

# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {
        # NIST SP 800-63B rev 4 sets 15 for a password that's the only
        # login factor, as it is on the pilots (8 only alongside MFA).
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 15},
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]


# Internationalization
LANGUAGE_CODE = "en-us"

LANGUAGES = [
    ("en", "English"),
    ("es", "Spanish"),
]

LOCALE_PATHS = [BASE_DIR / "app" / "locale"]

TIME_ZONE = "UTC"

USE_I18N = True

USE_TZ = True


# Static files (CSS, JavaScript, Images)
STATIC_URL = os.environ.get("STATIC_URL", "/static/")
STATIC_ROOT = BASE_DIR / "app" / "staticfiles"
STATICFILES_DIRS = []
MEDIA_URL = os.environ.get("MEDIA_URL", "/media/")
MEDIA_ROOT = BASE_DIR / "app" / "media"

# Storage — local filesystem in dev/test, S3 in prod/QA. Gated by USE_S3 rather
# than DEBUG directly, so a non-debug deploy can still run on local storage when
# it has no S3 creds. Default preserves the prior behavior: S3 whenever DEBUG is
# off, filesystem otherwise.
USE_S3 = (
    os.environ.get("USE_S3", "false" if DEBUG else "true").lower() == "true"
)
S3_CONNECTION = {
    "access_key": os.environ.get("AWS_ACCESS_KEY_ID", ""),
    "secret_key": os.environ.get("AWS_SECRET_ACCESS_KEY", ""),
    "region_name": os.environ.get("AWS_S3_REGION_NAME", "us-west-2"),
    "endpoint_url": os.environ.get("AWS_S3_ENDPOINT_URL") or None,
    "url_protocol": os.environ.get("AWS_S3_URL_PROTOCOL", "https:"),
}
AWS_STORAGE_PRIVATE_BUCKET_NAME = os.environ.get(
    "AWS_STORAGE_PRIVATE_BUCKET_NAME", "litigantportal-private-storage"
)
AWS_STORAGE_PUBLIC_BUCKET_NAME = os.environ.get(
    "AWS_STORAGE_PUBLIC_BUCKET_NAME", "litigantportal-storage"
)
# Temporarily disable public domain until DNS is configured
AWS_S3_PUBLIC_CUSTOM_DOMAIN = (
    None  # os.environ.get("AWS_S3_CUSTOM_DOMAIN") or None
)

if not USE_S3:
    STORAGES = {
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "public": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        },
    }
else:
    STORAGES = {
        "default": {
            "BACKEND": "storages.backends.s3.S3Storage",
            "OPTIONS": {
                **S3_CONNECTION,
                "bucket_name": AWS_STORAGE_PRIVATE_BUCKET_NAME,
                "querystring_auth": True,
                "file_overwrite": False,
                "location": "media",
            },
        },
        "public": {
            "BACKEND": "storages.backends.s3.S3Storage",
            "OPTIONS": {
                **S3_CONNECTION,
                "bucket_name": AWS_STORAGE_PUBLIC_BUCKET_NAME,
                "custom_domain": AWS_S3_PUBLIC_CUSTOM_DOMAIN,
                "querystring_auth": False,
                "file_overwrite": False,
                "location": "media",
            },
        },
        "staticfiles": {
            "BACKEND": "storages.backends.s3.S3ManifestStaticStorage",
            "OPTIONS": {
                **S3_CONNECTION,
                "bucket_name": AWS_STORAGE_PUBLIC_BUCKET_NAME,
                "custom_domain": AWS_S3_PUBLIC_CUSTOM_DOMAIN,
                "querystring_auth": False,
                "location": "static",
            },
        },
    }

# Django Cotton configuration
# Default: components in templates/cotton/ (e.g., <c-button> → templates/cotton/button.html)
COTTON_DIR = "cotton"

# Django Allauth configuration
AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
    "allauth.account.auth_backends.AuthenticationBackend",
]

SITE_ID = 1

# Allauth account settings
ACCOUNT_ADAPTER = "litigant_portal.app.adapters.AccountAdapter"
ACCOUNT_FORMS = {
    "reset_password": "litigant_portal.app.forms.PublicResetPasswordForm",
    "signup": "litigant_portal.app.forms.SignupForm",
}
ACCOUNT_LOGIN_METHODS = {"email"}  # Email-based login (not username)
ACCOUNT_SIGNUP_FIELDS = [
    "email*",
    "password1*",
    "password2*",
]  # Required fields
# The confirm click signs in, in the browser that signed up.
ACCOUNT_LOGIN_ON_EMAIL_CONFIRMATION = True
ACCOUNT_LOGOUT_ON_GET = False  # Require POST for CSRF protection
# No mail to addresses without an account: anyone could make us send it.
ACCOUNT_EMAIL_UNKNOWN_ACCOUNTS = False
ACCOUNT_EMAIL_SUBJECT_PREFIX = ""  # Our subjects name the court
# Reset and invite links, then confirm links. Each email states its own
# length in days.
PASSWORD_RESET_TIMEOUT = 7 * 24 * 60 * 60
ACCOUNT_EMAIL_CONFIRMATION_EXPIRE_DAYS = 7
# Two-factor: authenticator app codes and recovery codes.
MFA_ADAPTER = "litigant_portal.app.adapters.MFAAdapter"
MFA_SUPPORTED_TYPES = ["totp", "recovery_codes"]
# With it on, staff accounts must set up two-factor before anything else
# opens. Off unless turned on per instance.
STAFF_TWO_FACTOR_REQUIRED = (
    os.environ.get("STAFF_TWO_FACTOR_REQUIRED", "").strip().lower() == "true"
)
CSRF_FAILURE_VIEW = "litigant_portal.app.views.topic_flow.csrf_failure"
LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = "/"

# Email: SMTP when EMAIL_HOST is set, even under DEBUG. Without it, DEBUG
# prints mail to the console; elsewhere the instance drops mail and keeps
# the no-email admin flows.
# Locals stay lowercase: Django rejects EMAIL_HOST and friends as settings
# once MAILERS is defined.
_email_host = os.environ.get("EMAIL_HOST", "").strip()
# Implicit TLS (port 465) and STARTTLS (port 587) exclude each other.
_email_use_ssl = os.environ.get("EMAIL_USE_SSL", "").strip().lower() == "true"
if _email_host:
    _mailer = {
        "BACKEND": "django.core.mail.backends.smtp.EmailBackend",
        "OPTIONS": {
            "host": _email_host,
            "port": int(os.environ.get("EMAIL_PORT", "").strip() or 587),
            "username": os.environ.get("EMAIL_HOST_USER", ""),
            "password": os.environ.get("EMAIL_HOST_PASSWORD", ""),
            "use_tls": not _email_use_ssl
            and os.environ.get("EMAIL_USE_TLS", "").strip().lower() != "false",
            "use_ssl": _email_use_ssl,
            "timeout": 10,
        },
    }
elif DEBUG:
    _mailer = {"BACKEND": "django.core.mail.backends.console.EmailBackend"}
else:
    _mailer = {"BACKEND": "django.core.mail.backends.dummy.EmailBackend"}
MAILERS = {"default": _mailer}
EMAIL_ENABLED = DEBUG or bool(_email_host)
# New accounts confirm their address wherever real mail goes out.
ACCOUNT_EMAIL_VERIFICATION = "mandatory" if _email_host else "none"
# Sign-in already needs a confirmed address where confirming is possible.
# An unconfirmed second address must not block two-factor setup.
MFA_ALLOW_UNVERIFIED_EMAIL = True
DEFAULT_FROM_EMAIL = os.environ.get("DEFAULT_FROM_EMAIL", "").strip()
if not DEFAULT_FROM_EMAIL:
    if _email_host:
        raise ImproperlyConfigured(
            "DEFAULT_FROM_EMAIL must be set when EMAIL_HOST is set"
        )
    DEFAULT_FROM_EMAIL = "webmaster@localhost"

# Content Security Policy
# https://docs.djangoproject.com/en/6.0/ref/csp/


def s3_origins(bucket_name: str) -> tuple[str, ...]:
    """CSP origins for URLs served directly from an S3 bucket."""
    if S3_CONNECTION["endpoint_url"]:
        # Cover both path-style and virtual-host-style addressing.
        endpoint = urlsplit(S3_CONNECTION["endpoint_url"])
        return (
            f"{endpoint.scheme}://{endpoint.netloc}",
            f"{endpoint.scheme}://{bucket_name}.{endpoint.netloc}",
        )
    # Cover both the regional and legacy global AWS S3 endpoints.
    return (
        f"https://{bucket_name}"
        f".s3.{S3_CONNECTION['region_name']}.amazonaws.com",
        f"https://{bucket_name}.s3.amazonaws.com",
    )


# Allow assets from wherever the public S3 storage serves them: the CDN
# custom domain if configured, otherwise the S3 endpoint directly.
if AWS_S3_PUBLIC_CUSTOM_DOMAIN:
    asset_host = AWS_S3_PUBLIC_CUSTOM_DOMAIN.split("/", 1)[0]
    ASSET_ORIGINS = (f"{S3_CONNECTION['url_protocol']}//{asset_host}",)
elif USE_S3:
    ASSET_ORIGINS = s3_origins(AWS_STORAGE_PUBLIC_BUCKET_NAME)
else:
    ASSET_ORIGINS = ()

# Signed private-media URLs always point at the S3 endpoint (no CDN).
if USE_S3:
    PRIVATE_MEDIA_ORIGINS = s3_origins(AWS_STORAGE_PRIVATE_BUCKET_NAME)
else:
    PRIVATE_MEDIA_ORIGINS = ()

# Report-only until CSP_ENFORCED=true.
CSP_ENFORCED = os.environ.get("CSP_ENFORCED", "false").lower() == "true"
# Alpine.js CSP build — no unsafe-eval needed
_csp_policy = {
    "default-src": [CSP.SELF],
    "script-src": [CSP.SELF, *ASSET_ORIGINS],
    "style-src": [CSP.SELF, *ASSET_ORIGINS],
    # data: for inline, blob: for camera
    "img-src": [
        CSP.SELF,
        "data:",
        "blob:",
        *ASSET_ORIGINS,
        *PRIVATE_MEDIA_ORIGINS,
    ],
    "font-src": [CSP.SELF, "data:", *ASSET_ORIGINS],
    "connect-src": [CSP.SELF, *ASSET_ORIGINS, *PRIVATE_MEDIA_ORIGINS],
    "report-uri": ["/api/csp-report/"],
}
if CSP_ENFORCED:
    SECURE_CSP = _csp_policy
else:
    SECURE_CSP_REPORT_ONLY = _csp_policy

# Default primary key field type
# https://docs.djangoproject.com/en/5.2/ref/settings/#default-auto-field

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# QA uses HTTPS behind the proxy even when its environment enables DEBUG.
if not DEBUG or DEPLOYMENT_ENV == "qa":
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    CSRF_TRUSTED_ORIGINS = [
        f"https://{host}" for host in ALLOWED_HOSTS if host != "*"
    ]
    qa_origin = "https://qa.litigantportal.com"
    if DEPLOYMENT_ENV == "qa" and qa_origin not in CSRF_TRUSTED_ORIGINS:
        CSRF_TRUSTED_ORIGINS.append(qa_origin)

# Production security settings
# https://docs.djangoproject.com/en/5.2/howto/deployment/checklist/
if not DEBUG:
    SECURE_SSL_REDIRECT = True
    SECURE_REDIRECT_EXEMPT = [r"^api/health/$"]
    SECURE_HSTS_SECONDS = 31536000  # 1 year
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True

    # Additional security headers
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SECURE_REFERRER_POLICY = "same-origin"


# The court this deployment serves: sync_corpus imports its topics, flows,
# and site config. Unset imports every court's topics, flows, contacts,
# and resources (dev) and leaves the site's court fields alone.
CORPUS_COURT = os.environ.get("CORPUS_COURT") or None

# An anonymous session with no request for this many seconds is ended, so
# the next person on a shared device does not see it. 0 turns it off.
ANONYMOUS_SESSION_TIMEOUT_SECONDS = int(
    os.environ.get("ANONYMOUS_SESSION_TIMEOUT_SECONDS", "").strip() or 1800
)

# Audit window: cleanup_sessions keeps chat activity this many days.
AUDIT_RETENTION_DAYS = int(os.environ.get("AUDIT_RETENTION_DAYS", "90"))

# docassemble. Every URL is built from these settings; the corpus contributes
# only the interview reference (#879). With neither URL set, packet sections
# render without the interview button. Without a key the button falls back to
# the plain, unprefilled interview link. Both URLs are full bases including
# any path prefix (QA serves docassemble under /interview).
DOCASSEMBLE_BASE_URL = os.environ.get("DOCASSEMBLE_BASE_URL") or None
DOCASSEMBLE_API_KEY = os.environ.get("DOCASSEMBLE_API_KEY") or None
# Set when LP reaches docassemble at an address litigants cannot, e.g. an
# internal hostname: launch links are built on this base and the resume link
# is rewritten onto its origin. Unset falls back to DOCASSEMBLE_BASE_URL.
DOCASSEMBLE_PUBLIC_URL = os.environ.get("DOCASSEMBLE_PUBLIC_URL") or None
