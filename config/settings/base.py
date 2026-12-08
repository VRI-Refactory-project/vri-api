"""Base settings shared by every environment. Secrets come from .env."""

from datetime import timedelta
from pathlib import Path

import environ

BASE_DIR = Path(__file__).resolve().parent.parent.parent

env = environ.Env(
    DJANGO_DEBUG=(bool, False),
    CORS_ALLOW_ALL_ORIGINS=(bool, False),
)
# Loads .env when running outside Docker. In Docker, compose injects the same values.
environ.Env.read_env(BASE_DIR / ".env")

SECRET_KEY = env("SECRET_KEY")
DEBUG = env("DJANGO_DEBUG")
ALLOWED_HOSTS = env.list("ALLOWED_HOSTS", default=["localhost", "127.0.0.1"])

INSTALLED_APPS = [
    "daphne",  # must be first: makes runserver serve WebSockets too (V2-011)
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Third-party
    "channels",
    "rest_framework",
    "drf_spectacular",
    "drf_spectacular_sidecar",  # Swagger UI / ReDoc files served by us, not a CDN
    "corsheaders",
    "phonenumber_field",
    "rest_framework_simplejwt.token_blacklist",
    # Local apps
    "apps.accounts",
    "apps.interpreters",
    "apps.institutions",
    "apps.users",
    "apps.audit",
    "apps.administration",
    "apps.notifications",
    "apps.service_requests",
    "apps.realtime",
    "apps.community",
    "apps.wallet",
    "apps.billing",
]

MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",  # must be first
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "apps.accounts.middleware.PreventSharedBrowserJWTMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

# PostgreSQL. Hosted databases (Neon, Render, ...) give one DATABASE_URL, which wins when set.
# Otherwise the POSTGRES_* values configure the db container in docker-compose.yml.
if env("DATABASE_URL", default=""):
    DATABASES = {"default": env.db("DATABASE_URL")}
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": env("POSTGRES_DB"),
            "USER": env("POSTGRES_USER"),
            "PASSWORD": env("POSTGRES_PASSWORD"),
            "HOST": env(
                "DATABASE_HOST", default="db"
            ),  # "db" = service name in docker-compose.yml
            "PORT": env("DATABASE_PORT", default="5432"),
        }
    }

# --- Users and authentication ---
AUTH_USER_MODEL = "accounts.User"

# Users sign in with phone number OR email (see apps/accounts/backends.py).
AUTHENTICATION_BACKENDS = ["apps.accounts.backends.PhoneOrEmailBackend"]

# Local numbers like 0772123456 are read as Ugandan and stored as +256772123456.
PHONENUMBER_DEFAULT_REGION = "UG"
PHONENUMBER_DB_FORMAT = "E164"

# Argon2 first; existing PBKDF2 hashes still verify and are upgraded on next login.
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.Argon2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
]

# Password or numeric PIN, minimum 6 characters. Common PINs/passwords (123456, password...)
# are rejected, and login attempts are rate-limited (see "login" throttle below).
AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 8},
    },
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "apps.core.validators.NumberAndSpecialCharacterValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "Africa/Kampala"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

# Uploaded files (e.g. interpreter certificates) are saved here (git-ignored). There is deliberately no public
# MEDIA_URL route: certificates are personal documents and admins download them through a protected endpoint.
MEDIA_ROOT = BASE_DIR / "media"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# --- Cache (rate limits). Local memory is fine for development; production needs a shared cache,
# e.g. CACHE_URL=redis://redis:6379/1 (needs the "redis" package) or dbcache://django_cache.
CACHES = {"default": env.cache_url("CACHE_URL", default="locmemcache://")}

# --- Email (account recovery codes) ---
# Default prints emails in the backend logs, so codes are visible during development:
#   docker compose logs -f backend
# Production: set EMAIL_URL, e.g. smtp+tls://user:password@smtp.example.com:587
EMAIL_CONFIG = env.email_url("EMAIL_URL", default="consolemail://")
vars().update(EMAIL_CONFIG)
DEFAULT_FROM_EMAIL = env(
    "DEFAULT_FROM_EMAIL", default="SignConnect <no-reply@signconnect.local>"
)
BREVO_API_KEY = env("BREVO_API_KEY", default="")
# Public address of the white SignConnect logo shown at the top of emails (served by the web app,
# e.g. https://<web-address>/email-logo.png). Empty = the header shows the name as text.
EMAIL_LOGO_URL = env("EMAIL_LOGO_URL", default="")
WEB_APP_URL = env("WEB_APP_URL", default="https://138.68.41.10")
FRONTEND_URL = env("FRONTEND_URL", default=WEB_APP_URL)

# --- Expo Push Notifications ---
EXPO_PUSH_ENABLED = env.bool("EXPO_PUSH_ENABLED", default=False)
EXPO_ACCESS_TOKEN = env("EXPO_ACCESS_TOKEN", default="")
# --- Web Push (browser notifications) ---
# Off until you turn it on AND set the three values below. Make the key pair once (see .env.example).
WEB_PUSH_ENABLED = env.bool("WEB_PUSH_ENABLED", default=False)
WEB_PUSH_VAPID_PUBLIC_KEY = env("WEB_PUSH_VAPID_PUBLIC_KEY", default="")
WEB_PUSH_VAPID_PRIVATE_KEY = env("WEB_PUSH_VAPID_PRIVATE_KEY", default="")
WEB_PUSH_CONTACT = env("WEB_PUSH_CONTACT", default="")  # e.g. mailto:you@example.com

# --- Interpreter requests (V2-022) ---
# How long an interpreter has to answer an offer, and how long a request may wait before it fails.
REQUEST_OFFER_EXPIRY_SECONDS = env.int("REQUEST_OFFER_EXPIRY_SECONDS", default=60)
REQUEST_MAX_WAIT_SECONDS = env.int("REQUEST_MAX_WAIT_SECONDS", default=120)
# Emergency requests (V2-024): a shorter wait, quicker re-offers, and a cap per person per hour.
EMERGENCY_MAX_WAIT_SECONDS = env.int("EMERGENCY_MAX_WAIT_SECONDS", default=120)
EMERGENCY_OFFER_EXPIRY_SECONDS = env.int("EMERGENCY_OFFER_EXPIRY_SECONDS", default=30)
EMERGENCY_REQUESTS_PER_HOUR = env.int("EMERGENCY_REQUESTS_PER_HOUR", default=3)
# Lead time (in seconds) before an offer expires to send an urgency reminder push notification (V2-037-BE-03)
INTERPRETER_OFFER_REMINDER_LEAD_TIME = env.int(
    "INTERPRETER_OFFER_REMINDER_LEAD_TIME", default=15
)
# Move the request queue forward every time the uptime monitor calls /api/health/. Switch it on when
# no scheduler is available (Render free). Off by default.
DISPATCH_REQUESTS_ON_HEALTH = env.bool("DISPATCH_REQUESTS_ON_HEALTH", default=False)
# A waiting request is cancelled when the requester's app has not checked on it for this long (V2-009).
# Placeholder until the product owner decides (REQUESTER_DISCONNECT_GRACE_WINDOW is TBD).
# Booked sessions: close a booking and tell people when someone has not joined 10 minutes after the
# start. It relies on LiveKit's webhook reaching the API (that is what records who joined), so switch
# it off with BOOKED_SESSION_NO_SHOW=false if that webhook is not set up.
BOOKED_SESSION_NO_SHOW = env.bool("BOOKED_SESSION_NO_SHOW", default=True)
REQUESTER_DISCONNECT_GRACE_WINDOW = timedelta(
    seconds=env.int("REQUESTER_DISCONNECT_GRACE_WINDOW_SECONDS", default=120)
)

# LiveKit (V2-011). The key and secret must match livekit.yaml.
LIVEKIT_URL = env("LIVEKIT_URL", default="ws://localhost:7880")
LIVEKIT_API_KEY = env("LIVEKIT_API_KEY", default="")
LIVEKIT_API_SECRET = env("LIVEKIT_API_SECRET", default="")
LIVEKIT_TRANSCRIPTION_ENABLED = env.bool("LIVEKIT_TRANSCRIPTION_ENABLED", default=False)
LIVEKIT_TRANSCRIPTION_LANGUAGE = env("LIVEKIT_TRANSCRIPTION_LANGUAGE", default="multi")
LIVEKIT_TRANSCRIPTION_MODEL = env("LIVEKIT_TRANSCRIPTION_MODEL", default="nova-3")
LIVEKIT_TRANSCRIPTION_EMPTY_ROOM_TIMEOUT_SECONDS = env.int(
    "LIVEKIT_TRANSCRIPTION_EMPTY_ROOM_TIMEOUT_SECONDS", default=300
)
DEEPGRAM_API_KEY = env("DEEPGRAM_API_KEY", default="")
# Relay servers for calls behind strict firewalls (INFRA-03). Empty means none are sent to the apps.
LIVEKIT_STUN_URLS = env.list("LIVEKIT_STUN_URLS", default=[])
LIVEKIT_TURN_URLS = env.list("LIVEKIT_TURN_URLS", default=[])
LIVEKIT_TURN_USERNAME = env("LIVEKIT_TURN_USERNAME", default="")
LIVEKIT_TURN_CREDENTIAL = env("LIVEKIT_TURN_CREDENTIAL", default="")
# A call that has not connected this many seconds after the first person joined is marked failed (RT-03).
CALL_CONNECT_TIMEOUT_SECONDS = env.int("CALL_CONNECT_TIMEOUT_SECONDS", default=60)
# A session where nobody has joined this many seconds after it was created is marked failed.
CALL_WAIT_TIMEOUT_SECONDS = env.int("CALL_WAIT_TIMEOUT_SECONDS", default=300)
# The admin's live monitor marks a connected call running longer than this as needing attention (V2-047).
# 90 is a placeholder until the team confirms the number.
UNUSUAL_DURATION_THRESHOLD_MINUTES = env.int(
    "UNUSUAL_DURATION_THRESHOLD_MINUTES", default=90
)
# A booked session can be cancelled or moved by the person who booked it only while it starts more
# than this many hours from now (V2-051). 24 is a placeholder until Clarification C-04 is decided;
# 0 means changes are allowed right up to the start.
BOOKING_CHANGE_NOTICE_HOURS = env.int("BOOKING_CHANGE_NOTICE_HOURS", default=24)
# A booking longer than one block is split into blocks, each with its own interpreter (a 4 hour event is
# 2 blocks of 2 hours, a 6 hour event is 3). The longest booking is BOOKING_MAX_MINUTES in total.
BOOKING_BLOCK_MINUTES = env.int("BOOKING_BLOCK_MINUTES", default=120)
BOOKING_MAX_MINUTES = env.int("BOOKING_MAX_MINUTES", default=720)
# After someone leaves a call, they have this long to come back before the session is settled (V2-033).
SESSION_RECONNECT_GRACE_WINDOW_SECONDS = env.int(
    "SESSION_RECONNECT_GRACE_WINDOW_SECONDS", default=300
)

# --- Real-time (V2-011): Django Channels ---
# Redis lets every server process reach the same WebSocket groups. Without REDIS_URL (tests, CI)
# an in-memory layer is used, which only works inside one process.
# channels-redis waits for messages with a blocking Redis read of up to 5 seconds. redis-py 8 added a
# default 5-second socket read timeout, so on a quiet socket the read timed out just as Redis would
# have answered, and every WebSocket crashed after 5 seconds. Reads may take longer than that wait.
CHANNEL_REDIS_SOCKET_TIMEOUT_SECONDS = 15
if env("REDIS_URL", default=""):
    CHANNEL_LAYERS = {
        "default": {
            "BACKEND": "channels_redis.core.RedisChannelLayer",
            "CONFIG": {
                "hosts": [
                    {
                        "address": env("REDIS_URL"),
                        "socket_timeout": CHANNEL_REDIS_SOCKET_TIMEOUT_SECONDS,
                    }
                ]
            },
        }
    }
else:
    CHANNEL_LAYERS = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}

# --- Logging (recovery events are logged for audit; codes and passwords never are) ---
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "loggers": {"apps.accounts.recovery": {"handlers": ["console"], "level": "INFO"}},
}

# --- CORS (React web dashboard + React Native app) ---
CORS_ALLOW_ALL_ORIGINS = env("CORS_ALLOW_ALL_ORIGINS")
CORS_ALLOWED_ORIGINS = env.list("CORS_ALLOWED_ORIGINS", default=[])
CORS_ALLOW_CREDENTIALS = env.bool("CORS_ALLOW_CREDENTIALS", default=True)

REST_FRAMEWORK = {
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "apps.accounts.authentication.EnforcePasswordChangeJWTAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
    "DEFAULT_THROTTLE_CLASSES": [
        "rest_framework.throttling.ScopedRateThrottle",
    ],
    # Number of proxies in front of Django (nginx, load balancer). 0 locally. Without this, every user
    # looks like the proxy's IP and rate limits apply to the whole platform at once.
    "NUM_PROXIES": env.int("NUM_PROXIES", default=0),
    "DEFAULT_THROTTLE_RATES": {
        "login": "10/minute",
        "register": "20/hour",
        "availability_check": "60/minute",
        "recovery_request": "5/hour",
        "recovery_confirm": "10/minute",
        "email_verify_resend": "5/hour",
        "email_verify_confirm": "10/minute",
    },
}

# --- JWT (mobile app and web dashboards send: Authorization: Bearer <access token>) ---
SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=30),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=7),
    "AUTH_HEADER_TYPES": ("Bearer",),
    "UPDATE_LAST_LOGIN": True,
}

# --- Swagger / OpenAPI (drf-spectacular) ---
SPECTACULAR_SETTINGS = {
    "TITLE": "SignConnect VRI API",
    "DESCRIPTION": "Backend API for the SignConnect Video Remote Interpreting platform.",
    "VERSION": "0.1.0",
    "SERVE_INCLUDE_SCHEMA": False,
    "SCHEMA_PATH_PREFIX": r"/api/v[0-9]+",
    "COMPONENT_SPLIT_REQUEST": True,
    "SWAGGER_UI_SETTINGS": {"persistAuthorization": True},
    # One name for a choice list that several fields share (otherwise Swagger warns about it).
    "ENUM_NAME_OVERRIDES": {
        "VerificationStatusEnum": "apps.interpreters.models.VerificationStatus",
        "StaffRoleEnum": "apps.institutions.models.StaffRole",  # V2-006, so it is not confused with user roles
        "ServiceRequestStatusEnum": "apps.service_requests.models.ServiceRequest.Status",  # V2-009
        "SpecialisationEnum": "apps.interpreters.models.Specialisation",
    },
    # Serve the docs UI from our own static files. Some networks (e.g. campus Wi-Fi) block
    # cdn.jsdelivr.net, which leaves /api/docs/ as a blank page.
    "SWAGGER_UI_DIST": "SIDECAR",
    "SWAGGER_UI_FAVICON_HREF": "SIDECAR",
    "REDOC_DIST": "SIDECAR",
}

# --- Wallet and payments (Flutterwave, Uganda mobile money) ---
# Leave the keys empty and payments stay switched off: the wallet answers "not available yet".
# Use the sandbox (_TEST) keys until the client's business has passed Flutterwave's KYC.
FLUTTERWAVE_SECRET_KEY = env("FLUTTERWAVE_SECRET_KEY", default="")
FLUTTERWAVE_BASE_URL = env(
    "FLUTTERWAVE_BASE_URL", default="https://api.flutterwave.com/v3"
)
# The "secret hash" you type into Flutterwave's webhook settings; they send it back in `verif-hash`.
FLUTTERWAVE_WEBHOOK_HASH = env("FLUTTERWAVE_WEBHOOK_HASH", default="")
# Whole UGX.
WALLET_MIN_AMOUNT = env.int("WALLET_MIN_AMOUNT", default=1000)
WALLET_MAX_TOPUP = env.int("WALLET_MAX_TOPUP", default=2000000)
# The first minutes of every session a Deaf user has are free (shown on the My Payments page).
SESSION_FREE_MINUTES = env.int("SESSION_FREE_MINUTES", default=5)

# --- Billing: institution subscriptions and invoices (apps/billing) ---
# SignConnect's own details, printed on every invoice. They are PLACEHOLDERS until the real ones are
# set on the server: while the TIN is the placeholder or any bank detail is empty, invoice PDFs carry a
# "DRAFT" watermark and the admin Billing page shows a warning (apps/billing/company.py).
SIGNCONNECT_COMPANY_NAME = env("SIGNCONNECT_COMPANY_NAME", default="SignConnect")
SIGNCONNECT_TIN = env("SIGNCONNECT_TIN", default="1000000000")  # placeholder, deliberately not a real TIN
SIGNCONNECT_ADDRESS = env("SIGNCONNECT_ADDRESS", default="Kampala, Uganda")
# Printed on invoices; placeholders (see apps/billing/company.py) until set.
SIGNCONNECT_BILLING_EMAIL = env("SIGNCONNECT_BILLING_EMAIL", default="")
SIGNCONNECT_PHONE = env("SIGNCONNECT_PHONE", default="")
SIGNCONNECT_BANK_NAME = env("SIGNCONNECT_BANK_NAME", default="")
SIGNCONNECT_BANK_ACCOUNT_NAME = env("SIGNCONNECT_BANK_ACCOUNT_NAME", default="")
SIGNCONNECT_BANK_ACCOUNT_NUMBER = env("SIGNCONNECT_BANK_ACCOUNT_NUMBER", default="")
SIGNCONNECT_BANK_BRANCH = env("SIGNCONNECT_BANK_BRANCH", default="")
SIGNCONNECT_BANK_SWIFT = env("SIGNCONNECT_BANK_SWIFT", default="")
# SignConnect is not VAT registered: invoices charge no VAT. Institutions that withhold tax (government,
# large companies, NGOs) may deduct this percentage and pay it to URA, then send SignConnect the WHT
# certificate; the invoice is still paid in full (bank payment + withholding tax).
BILLING_WHT_PERCENT = env.int("BILLING_WHT_PERCENT", default=6)
BILLING_PAYMENT_TERMS_DAYS = env.int("BILLING_PAYMENT_TERMS_DAYS", default=14)
# --- Institution billing, pricing v2 (the client's package pricing; apps/billing) ---
# Plans (fee, included minutes, price per minute) are set on the admin Billing page, not here.
# Every new institution gets this many free trial calls, once; each is free up to the minutes below.
BILLING_TRIAL_CALLS = env.int("BILLING_TRIAL_CALLS", default=5)
BILLING_TRIAL_CALL_MINUTES = env.int("BILLING_TRIAL_CALL_MINUTES", default=10)
# A call left running never counts for more than a full day.
BILLING_MAX_SESSION_MINUTES = env.int("BILLING_MAX_SESSION_MINUTES", default=480)
# What an interpreter earns per minute on institution sessions (the client's package pricing), whatever the
# institution's package. Deaf users' own sessions still pay from the price list (pricing.py) until Deaf users
# move to the packages too. Long bookings are split into BOOKING_BLOCK_MINUTES blocks with one interpreter
# each, so no minute is ever paid or charged twice.
INTERPRETER_RATE_PER_MINUTE = env.int("INTERPRETER_RATE_PER_MINUTE", default=300)
# The most booked time one interpreter can be given on one day (8 hours).
INTERPRETER_MAX_MINUTES_PER_DAY = env.int("INTERPRETER_MAX_MINUTES_PER_DAY", default=480)
# The admins (and staff) are told when this many included minutes are left, and this many days before the
# plan renews.
BILLING_LOW_MINUTES_WARNING = env.int("BILLING_LOW_MINUTES_WARNING", default=50)
BILLING_RENEWAL_REMINDER_DAYS = env.int("BILLING_RENEWAL_REMINDER_DAYS", default=7)
# An invoice this many days past its due date pauses normal calls until it is paid...
BILLING_OVERDUE_GRACE_DAYS = env.int("BILLING_OVERDUE_GRACE_DAYS", default=14)
# ...and only this many emergency calls can be made until then (the client's concern: misuse).
BILLING_EMERGENCY_CALLS_WHILE_BLOCKED = env.int("BILLING_EMERGENCY_CALLS_WHILE_BLOCKED", default=2)
# Institutions without a plan (every approved one is put on the default plan, so normally none).
BILLING_REQUIRE_PLAN = env.bool("BILLING_REQUIRE_PLAN", default=False)
# --- Deaf users' own sessions: what a session costs (apps/billing/pricing.py) ---
# From the VRI pricing model. Money is whole UGX. Change them in the .env, not in code.
# What the interpreter earns for a session of each length ("minutes:earning", from the price list).
# A session between two rows is priced in proportion; past the last row its per-minute rate carries on.
PRICING_EARNINGS_BY_LENGTH = env(
    "PRICING_EARNINGS_BY_LENGTH", default="15:25000,30:40000,60:70000"
)
PRICING_PLATFORM_FEE_PERCENT = env.int("PRICING_PLATFORM_FEE_PERCENT", default=15)
PRICING_URGENT_SURCHARGE_PERCENT = env.int(
    "PRICING_URGENT_SURCHARGE_PERCENT", default=30
)
PRICING_SPECIALISED_SURCHARGE_PERCENT = env.int(
    "PRICING_SPECIALISED_SURCHARGE_PERCENT", default=20
)
PRICING_ROUND_UP_TO = env.int("PRICING_ROUND_UP_TO", default=1000)
# The first minutes of every session cost the person nothing (SESSION_FREE_MINUTES, above).
# The subsidy: people who registered by the end of the offer get a discount, and some free minutes a month.
# BILLING_START_DATE (YYYY-MM-DD) is the day charging starts; empty means nobody is eligible yet.
BILLING_START_DATE = env("BILLING_START_DATE", default="")
SUBSIDY_OFFER_DAYS = env.int("SUBSIDY_OFFER_DAYS", default=15)
# Off (0) until the client confirms the subsidy: it is not in their package pricing.
SUBSIDY_DISCOUNT_PERCENT = env.int("SUBSIDY_DISCOUNT_PERCENT", default=0)
SUBSIDY_FREE_MINUTES_PER_MONTH = env.int("SUBSIDY_FREE_MINUTES_PER_MONTH", default=0)
# How a Deaf user's session is collected when it ends: "" (off, the charge waits), "fake" (testing only,
# no money moves) or later "flutterwave". Interpreters are only credited once the money is collected.
SESSION_PAYMENT_PROVIDER = env("SESSION_PAYMENT_PROVIDER", default="")
