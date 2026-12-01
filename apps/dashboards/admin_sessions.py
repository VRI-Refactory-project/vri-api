"""The administrator's Sessions page: Upcoming and Past, next to the live monitor (live_sessions.py).

Upcoming: every booking that has not started yet, platform-wide.
Past: every session that is over. That is each request that finished (completed, cancelled, failed,
whether asked for on demand or booked), plus bookings that never became a call: cancelled ones, and
ones whose time passed without a call (missed, or no interpreter took them).

Metadata only, as on the live monitor: who, when, what kind, how long and how it ended. Nothing said in
a session, no request description and no feedback is ever part of a row.
"""

from datetime import datetime, time

from django.contrib.auth import get_user_model
from django.db.models import Q
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import IsAdminRole
from apps.interpreters import scheduling
from apps.interpreters.models import ScheduledSession
from apps.realtime.models import VideoSession
from apps.service_requests.models import ServiceRequest
from apps.service_requests.serializers import session_duration_minutes

User = get_user_model()
Booking = ScheduledSession.Status
Request = ServiceRequest.Status

PAGE_SIZE = 25

ROLE_LABELS = {
    User.Role.DEAF_HOH: "Deaf user",
    User.Role.INSTITUTION: "Institution staff",
}

OUTCOME_LABELS = {
    "completed": "Completed",
    "cancelled": "Cancelled",
    "no_interpreter": "No interpreter found",
    "call_failed": "Call did not connect",
    "missed": "Missed",
}
UPCOMING_STATUSES = (Booking.PENDING, Booking.CONFIRMED)


def _person(user):
    if user is None:
        return None
    return {
        "name": user.full_name,
        "role_label": ROLE_LABELS.get(user.role, user.get_role_display()),
    }


def _iso(value):
    return timezone.localtime(value).isoformat() if value else None


def _page(request, rows):
    """{"count", "page", "page_size", "results"} for ?page= (from 1)."""
    raw = request.query_params.get("page", "1")
    if not raw.isdigit() or int(raw) < 1:
        raise ValidationError({"page": ["Give a page number from 1."]})
    page = int(raw)
    start = (page - 1) * PAGE_SIZE
    return {
        "count": len(rows),
        "page": page,
        "page_size": PAGE_SIZE,
        "results": rows[start:start + PAGE_SIZE],
    }


def _day(request, name):
    raw = request.query_params.get(name, "").strip()
    if not raw:
        return None
    try:
        return datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        raise ValidationError({name: ["Give a date as YYYY-MM-DD."]}) from None


def _search_terms(request):
    search = request.query_params.get("search", "").strip()
    number = search.lstrip("#")
    return search, int(number) if number.isdigit() else None


# --- Upcoming --------------------------------------------------------------------------------------


def upcoming_row(booking):
    return {
        "id": booking.pk,
        "starts_at": _iso(booking.starts_at),
        "duration_minutes": booking.duration,
        "session_type": booking.session_type,
        "session_type_label": scheduling._label(booking),
        "status": booking.status,
        "booked_by": _person(booking.deaf_user),
        "institution": booking.institution.organisation_name if booking.institution_id else None,
        "interpreter": booking.interpreter.user.full_name if booking.interpreter_id else None,
    }


class AdminUpcomingSessionListView(APIView):
    """Every booking that has not started yet, soonest first, 25 to a page."""

    permission_classes = [IsAdminRole]

    @extend_schema(
        tags=["Dashboards"],
        summary="Upcoming booked sessions (admin Sessions page)",
        parameters=[
            OpenApiParameter("status", OpenApiTypes.STR, enum=list(UPCOMING_STATUSES)),
            OpenApiParameter("search", OpenApiTypes.STR, description="Booking number, a name or the institution."),
            OpenApiParameter("page", OpenApiTypes.INT),
        ],
    )
    def get(self, request):
        bookings = scheduling.upcoming(
            ScheduledSession.objects.filter(status__in=UPCOMING_STATUSES)
        ).select_related("deaf_user", "institution", "interpreter__user")

        status = request.query_params.get("status", "").strip().upper()
        if status:
            if status not in UPCOMING_STATUSES:
                raise ValidationError({"status": ["Give PENDING or CONFIRMED."]})
            bookings = bookings.filter(status=status)

        search, number = _search_terms(request)
        if search:
            matches = (
                Q(deaf_user__full_name__icontains=search)
                | Q(interpreter__user__full_name__icontains=search)
                | Q(institution__organisation_name__icontains=search)
            )
            if number is not None:
                matches |= Q(pk=number)
            bookings = bookings.filter(matches)

        rows = [upcoming_row(b) for b in bookings.order_by("date", "time")]
        return Response(_page(request, rows))


# --- Past ------------------------------------------------------------------------------------------

FINISHED = (Request.COMPLETED, Request.CANCELLED, Request.FAILED)


def call_outcome(service_request):
    booking = getattr(service_request, "scheduled_session", None)
    if booking is not None and booking.no_show:
        return "missed"
    if service_request.status == Request.CANCELLED:
        return "cancelled"
    if service_request.status == Request.FAILED:
        return "no_interpreter"
    call = getattr(service_request, "video_session", None)
    if call is not None and call.status == VideoSession.Status.FAILED:
        return "call_failed"
    return "completed"


def call_row(service_request):
    booking = getattr(service_request, "scheduled_session", None)
    outcome = call_outcome(service_request)
    interpreter = service_request.interpreter if service_request.assigned_at else None
    return {
        "kind": "request",
        "id": service_request.pk,
        "when": _iso(booking.starts_at if booking else service_request.created_at),
        "channel": "booked" if booking else "on_demand",
        "session_type": service_request.specialisation_required,
        "session_type_label": service_request.get_specialisation_required_display(),
        "priority": service_request.priority,
        "requested_by": _person(service_request.requester),
        "institution": (
            service_request.institution.organisation_name if service_request.institution_id else None
        ),
        "interpreter": interpreter.user.full_name if interpreter else None,
        "duration_minutes": session_duration_minutes(service_request) if outcome == "completed" else None,
        "outcome": outcome,
        "outcome_label": OUTCOME_LABELS[outcome],
    }


def booking_outcome(booking):
    if booking.status == Booking.CANCELLED:
        return "cancelled"
    if booking.status == Booking.PENDING:
        return "no_interpreter"
    return "missed"  # confirmed, but nobody opened the call


def booking_row(booking):
    outcome = booking_outcome(booking)
    return {
        "kind": "booking",
        "id": booking.pk,
        "when": _iso(booking.starts_at),
        "channel": "booked",
        "session_type": booking.session_type,
        "session_type_label": scheduling._label(booking),
        "priority": "NORMAL",
        "requested_by": _person(booking.deaf_user),
        "institution": booking.institution.organisation_name if booking.institution_id else None,
        "interpreter": booking.interpreter.user.full_name if booking.interpreter_id else None,
        "duration_minutes": None,
        "outcome": outcome,
        "outcome_label": "Cancelled booking" if outcome == "cancelled" else OUTCOME_LABELS[outcome],
    }


class AdminPastSessionListView(APIView):
    """Every session that is over, newest first, 25 to a page (see the module docstring)."""

    permission_classes = [IsAdminRole]

    @extend_schema(
        tags=["Dashboards"],
        summary="Past sessions (admin Sessions page)",
        parameters=[
            OpenApiParameter("outcome", OpenApiTypes.STR, enum=list(OUTCOME_LABELS)),
            OpenApiParameter("search", OpenApiTypes.STR, description="Session number, a name or the institution."),
            OpenApiParameter("from", OpenApiTypes.DATE, description="From this day (Kampala time), inclusive."),
            OpenApiParameter("to", OpenApiTypes.DATE, description="Up to this day, inclusive."),
            OpenApiParameter("page", OpenApiTypes.INT),
        ],
    )
    def get(self, request):
        outcome = request.query_params.get("outcome", "").strip()
        if outcome and outcome not in OUTCOME_LABELS:
            raise ValidationError({"outcome": [f"Give one of: {', '.join(OUTCOME_LABELS)}."]})
        start, end = _day(request, "from"), _day(request, "to")
        if start and end and start > end:
            raise ValidationError({"from": ["The start date is after the end date."]})

        calls = ServiceRequest.objects.filter(status__in=FINISHED).select_related(
            "requester", "institution", "interpreter__user", "scheduled_session", "video_session"
        )
        bookings = ScheduledSession.objects.filter(service_request__isnull=True).select_related(
            "deaf_user", "institution", "interpreter__user"
        )
        # Bookings with no call that are over: cancelled, or their time has passed.
        not_started = scheduling.upcoming(ScheduledSession.objects.all()).values("pk")
        bookings = bookings.filter(Q(status=Booking.CANCELLED) | ~Q(pk__in=not_started))

        search, number = _search_terms(request)
        if search:
            call_match = (
                Q(requester__full_name__icontains=search)
                | Q(interpreter__user__full_name__icontains=search)
                | Q(institution__organisation_name__icontains=search)
            )
            booking_match = (
                Q(deaf_user__full_name__icontains=search)
                | Q(interpreter__user__full_name__icontains=search)
                | Q(institution__organisation_name__icontains=search)
            )
            if number is not None:
                call_match |= Q(pk=number)
                booking_match |= Q(pk=number)
            calls, bookings = calls.filter(call_match), bookings.filter(booking_match)

        rows = [call_row(c) for c in calls] + [booking_row(b) for b in bookings]
        if outcome:
            rows = [row for row in rows if row["outcome"] == outcome]
        if start:
            first = timezone.make_aware(datetime.combine(start, time.min)).isoformat()
            rows = [row for row in rows if row["when"] >= first]
        if end:
            last = timezone.make_aware(datetime.combine(end, time.max)).isoformat()
            rows = [row for row in rows if row["when"] <= last]
        rows.sort(key=lambda row: row["when"], reverse=True)
        return Response(_page(request, rows))
