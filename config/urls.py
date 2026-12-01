import logging

from django.conf import settings
from django.contrib import admin
from django.db import connection
from django.http import JsonResponse
from django.urls import include, path
from drf_spectacular.views import (
    SpectacularAPIView,
    SpectacularRedocView,
    SpectacularSwaggerView,
)

from apps.interpreters import scheduling
from apps.realtime.views import SessionHistoryView
from apps.service_requests.services import sweep
from apps.service_requests.views import (
    InterpreterOffersView,
    InterpreterSessionListView,
)
from apps.administration.support_requests import (
    MySupportRequestListView,
    SupportRequestCreateView,
)

logger = logging.getLogger(__name__)


def health(request):
    """Answer "ok" after a trivial database query.

    An uptime monitor pinging this keeps the free Render server and the free Neon database awake.
    """
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")
    if settings.DISPATCH_REQUESTS_ON_HEALTH:
        # The monitor calls this every few minutes, which is how the request queue moves on the free
        # server. A problem here must never make the health check itself fail.
        try:
            sweep()
        except Exception:
            logger.exception("Request queue sweep failed")
        try:
            scheduling.sweep()
        except Exception:
            logger.exception("Booked session sweep failed")
    return JsonResponse({"status": "ok"})


urlpatterns = [
    path(
        "api/v1/support/requests/mine/",
        MySupportRequestListView.as_view(),
        name="support-request-mine",
    ),
    path("api/v1/support/requests/", SupportRequestCreateView.as_view(), name="support-request-create"),
    path("api/health/", health, name="health"),
    # Django Admin
    path("admin/", admin.site.urls),
    # API v1 Endpoints
    path("api/v1/", include("apps.accounts.urls")),
    path(
        "api/v1/interpreters/me/requests/",
        InterpreterOffersView.as_view(),
        name="interpreter-offers",
    ),  # V2-022, requests offered to the signed-in interpreter
    path(
        "api/v1/interpreters/me/sessions/",
        InterpreterSessionListView.as_view(),
        name="interpreter-session-list",
    ),
    path(
        "api/v1/sessions/history/",
        SessionHistoryView.as_view(),
        name="session-history",
    ),  # V2-035, personal video session history
    path(
        "api/v1/interpreters/me/offers/",
        include("apps.service_requests.interpreter_urls"),
    ),  # V2-010, accept or decline an offer
    path("api/v1/interpreters/", include("apps.interpreters.urls")),
    path(
        "api/v1/manage/interpreters/",
        include("apps.interpreters.manage_urls"),
    ),  # V2-045, admins only
    path("api/v1/dashboard/", include("apps.dashboards.urls")),
    path(
        "api/v1/institutions/",
        include("apps.institutions.urls"),
    ),  # V2-005, the institution's own data
    path("api/v1/community/", include("apps.community.urls")),  # Deaf users connecting
    path("api/v1/wallet/", include("apps.wallet.urls")),  # Wallet, top-ups, payouts
    path("api/v1/billing/", include("apps.billing.urls")),  # Institution subscriptions and invoices
    path("api/v1/auth/", include("apps.users.urls")),  # Web Registration endpoint
    path(
        "api/v1/administration/",
        include("apps.administration.urls"),
    ),
    # OpenAPI Schema & Documentation
    path("api/schema/", SpectacularAPIView.as_view(), name="schema"),
    path(
        "api/docs/",
        SpectacularSwaggerView.as_view(url_name="schema"),
        name="swagger-ui",
    ),
    path(
        "api/redoc/",
        SpectacularRedocView.as_view(url_name="schema"),
        name="redoc",
    ),
    path(
        "api/v1/notifications/",
        include("apps.notifications.urls"),
    ),
    path(
        "api/v1/requests/",
        include("apps.service_requests.urls"),
    ),
    path(
        "api/v1/realtime/",
        include("apps.realtime.urls"),
    ),  # V2-011, WebSocket tickets
]
