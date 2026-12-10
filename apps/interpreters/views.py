import os
import uuid
from datetime import date, timedelta

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Avg, Count, Q
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
    inline_serializer,
)
from rest_framework import generics, permissions, serializers, viewsets
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.billing.limits import BillingBlocked, ensure_may_start
from apps.core.permissions import (
    HasVerifiedEmail,
    IsAdminRole,
    IsInterpreter,
    user_institution,
)
from apps.service_requests.models import ServiceRequest

from . import scheduling, verification
from . import specialisations as library
from .availability import (
    monday_of,
    month_exceptions,
    unavailable_reason,
    week_schedule,
)
from .models import (
    AvailabilityPeriod,
    CertificationDocument,
    DateException,
    InterpreterAvailability,
    InterpreterProfile,
    ScheduledSession,
    ScheduledSessionOffer,
    VerificationDecision,
    VerificationStatus,
    WeeklyAvailability,
)
from .serializers import (
    AvailabilityPeriodSerializer,
    AvailabilityStatusSerializer,
    AvailabilityStatusUpdateSerializer,
    BookedSessionSerializer,
    CertificationDocumentSerializer,
    DayScheduleSerializer,
    DayUpdateSerializer,
    DecisionReasonOptionalSerializer,
    DecisionReasonRequiredSerializer,
    InterpreterAvailabilitySerializer,
    InterpreterProfileSerializer,
    InterpreterSessionHistorySerializer,
    ManageInterpreterDetailSerializer,
    ManageInterpreterListSerializer,
    MonthExceptionsSerializer,
    MonthQuerySerializer,
    ScheduledSessionSerializer,
    WeekQuerySerializer,
    WeekScheduleSerializer,
)

User = get_user_model()


@extend_schema(
    tags=["Interpreter Profile Management"],
    summary="Upload interpreter certification document",
    description=(
        "Upload a PDF or image certification document for administrative "
        "verification and onboarding (V2-003)."
    ),
)
class CertificationUploadView(generics.CreateAPIView):
    # Email first: certificates are only accepted once the interpreter has confirmed their email.
    permission_classes = (permissions.IsAuthenticated, IsInterpreter, HasVerifiedEmail)
    parser_classes = (MultiPartParser, FormParser)
    serializer_class = CertificationDocumentSerializer

    def perform_create(self, serializer):
        profile, _ = InterpreterProfile.objects.get_or_create(user=self.request.user)
        uploaded_file = self.request.FILES.get("document")
        document_name = (
            uploaded_file.name if uploaded_file else "Certification Document"
        )
        with transaction.atomic():
            serializer.save(
                interpreter=profile,
                document_name=document_name,
            )
            # A rejected interpreter can resubmit through this same upload endpoint.
            # Put the application back in the admin review queue only after the
            # certificate has passed validation and has been saved successfully.
            if profile.verification_status == VerificationStatus.REJECTED:
                profile.verification_status = VerificationStatus.INACTIVE
                profile.is_available = False
                profile.save(
                    update_fields=["verification_status", "is_available", "updated_at"]
                )


@extend_schema(
    tags=["Interpreter Profile Management"],
    summary="Get or update current interpreter profile",
    description=(
        "Retrieve or update profile details for the authenticated interpreter "
        "(V2-068).\n\n"
        "**Fields supported:**\n"
        "- `specialisations`: List of values from `GET /api/v1/interpreters/specialisations/`.\n"
        "- `specialisation`: Legacy single value (becomes a one-item `specialisations`).\n"
        "- `specialisation_other`: Custom text required when `OTHER` is selected.\n"
        "- `sign_languages`: List of sign language preferences.\n"
        "- `is_available`: Boolean status toggle requiring approved verification.\n"
        "- `working_hours_schedule`: JSON schedule definition."
    ),
)
class InterpreterProfileDetailView(generics.RetrieveUpdateAPIView):
    permission_classes = (permissions.IsAuthenticated, IsInterpreter)
    serializer_class = InterpreterProfileSerializer

    def get_object(self):
        profile, _ = InterpreterProfile.objects.get_or_create(user=self.request.user)
        return profile


@extend_schema(
    tags=["Interpreter Profile Management"],
    summary="Get current interpreter rating and completed session count",
    description=(
        "Returns public aggregate metrics for the authenticated interpreter. "
        "Ratings are calculated from feedback submitted by session requesters."
    ),
    responses={
        200: inline_serializer(
            "InterpreterProfileMetrics",
            {
                "average_rating": serializers.FloatField(allow_null=True),
                "completed_sessions": serializers.IntegerField(),
            },
        )
    },
)
class InterpreterProfileMetricsView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsInterpreter)

    def get(self, request):
        profile, _ = InterpreterProfile.objects.get_or_create(user=request.user)
        from apps.realtime.ratings import deaf_completed_session_feedback

        ratings = deaf_completed_session_feedback().filter(interpreter=profile)
        average = ratings.aggregate(value=Avg("rating"))["value"]
        completed = (
            ServiceRequest.objects.filter(
                interpreter=profile,
                status=ServiceRequest.Status.COMPLETED,
                video_session__status="ended",
            )
            .distinct()
            .count()
        )
        return Response(
            {
                "average_rating": float(average) if average is not None else None,
                "completed_sessions": completed,
            }
        )


@extend_schema(summary="List or create interpreter availability periods")
class InterpreterAvailabilityListCreateView(generics.ListCreateAPIView):
    permission_classes = (permissions.IsAuthenticated, IsInterpreter)
    serializer_class = InterpreterAvailabilitySerializer

    def get_profile(self):
        profile, _ = InterpreterProfile.objects.get_or_create(user=self.request.user)
        return profile

    def get_queryset(self):
        return InterpreterAvailability.objects.filter(interpreter=self.get_profile())

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["availability_profile"] = self.get_profile()
        return context

    def perform_create(self, serializer):
        serializer.save(interpreter=self.get_profile())


@extend_schema(summary="Retrieve, update or delete an availability period")
class InterpreterAvailabilityDetailView(generics.RetrieveUpdateDestroyAPIView):
    permission_classes = (permissions.IsAuthenticated, IsInterpreter)
    serializer_class = InterpreterAvailabilitySerializer

    def get_queryset(self):
        return InterpreterAvailability.objects.filter(
            interpreter__user=self.request.user
        )

    def get_serializer_context(self):
        context = super().get_serializer_context()
        profile, _ = InterpreterProfile.objects.get_or_create(user=self.request.user)
        context["availability_profile"] = profile
        return context


# --- V2-045: admin verification (/api/v1/manage/interpreters/) -------------------------------


def manageable_interpreters():
    """Interpreter accounts only: other roles that happen to have a profile never show up for review."""
    return InterpreterProfile.objects.filter(
        user__role=User.Role.INTERPRETER
    ).select_related("user")


def review_queryset():
    """Everything the review page shows, fetched in a few queries."""
    return (
        manageable_interpreters()
        .annotate(certification_count=Count("certifications"))
        .prefetch_related("certifications", "decisions__admin")
    )


@extend_schema(
    tags=["Manage"],
    summary="Interpreter verification queue",
    parameters=[
        OpenApiParameter(
            "status",
            OpenApiTypes.STR,
            OpenApiParameter.QUERY,
            enum=VerificationStatus.values,
            description="Only interpreters with this status, e.g. INACTIVE for the pending-review queue.",
        )
    ],
)
class ManageInterpreterListView(generics.ListAPIView):
    """Interpreters for admins to review, oldest first, so the longest-waiting are reviewed first."""

    permission_classes = [IsAdminRole]
    serializer_class = ManageInterpreterListSerializer

    def get_queryset(self):
        queryset = manageable_interpreters().annotate(
            certification_count=Count("certifications")
        )
        status = self.request.query_params.get("status")
        if status:
            if status not in VerificationStatus.values:
                raise ValidationError(
                    {
                        "status": [
                            f"Choose one of: {', '.join(VerificationStatus.values)}."
                        ]
                    }
                )
            queryset = queryset.filter(verification_status=status)
        return queryset.order_by("created_at", "id")


@extend_schema(
    tags=["Manage"],
    summary="Interpreter review details (certificates and decision history)",
)
class ManageInterpreterDetailView(generics.RetrieveAPIView):
    permission_classes = [IsAdminRole]
    serializer_class = ManageInterpreterDetailSerializer

    def get_queryset(self):
        return review_queryset()


class CertificationFileView(APIView):
    """Download an interpreter's certificate. Admins only: certificates are never served from a public URL."""

    permission_classes = [IsAdminRole]

    @extend_schema(
        tags=["Manage"],
        summary="Download a certification document",
        responses={
            (200, "application/octet-stream"): OpenApiTypes.BINARY,
            404: OpenApiResponse(
                description="No such certificate for this interpreter, or the file is missing."
            ),
        },
    )
    def get(self, request, pk, cert_id):
        cert = get_object_or_404(
            CertificationDocument.objects.filter(
                interpreter__in=manageable_interpreters()
            ),
            pk=cert_id,
            interpreter_id=pk,
        )
        try:
            handle = cert.document.open("rb")
        except FileNotFoundError:
            raise Http404("The file for this certificate is missing.")
        return FileResponse(handle, filename=os.path.basename(cert.document.name))


class ManageInterpreterDecisionView(APIView):
    """Shared code for approve / reject / deactivate / reactivate.

    Applies the decision, then returns the updated review details.
    """

    permission_classes = [IsAdminRole]
    action = None
    serializer_class = DecisionReasonOptionalSerializer

    def post(self, request, pk):
        profile = get_object_or_404(manageable_interpreters(), pk=pk)
        body = self.serializer_class(data=request.data)
        body.is_valid(raise_exception=True)
        verification.decide(
            profile.pk, self.action, request.user, body.validated_data["reason"]
        )
        updated = review_queryset().get(pk=profile.pk)
        return Response(
            ManageInterpreterDetailSerializer(
                updated, context={"request": request}
            ).data
        )


DECISION_ERRORS = {
    400: OpenApiResponse(
        description="Not allowed from the interpreter's current status, or a field is missing."
    ),
    404: OpenApiResponse(description="No interpreter with this id."),
}


@extend_schema(
    tags=["Manage"],
    summary="Approve an interpreter (they can then receive requests)",
    request=DecisionReasonOptionalSerializer,
    responses={200: ManageInterpreterDetailSerializer, **DECISION_ERRORS},
)
class ApproveInterpreterView(ManageInterpreterDecisionView):
    """Pending or rejected -> APPROVED. Needs at least one uploaded certificate."""

    action = VerificationDecision.Action.APPROVE


@extend_schema(
    tags=["Manage"],
    summary="Reject an interpreter's verification (reason required)",
    request=DecisionReasonRequiredSerializer,
    responses={200: ManageInterpreterDetailSerializer, **DECISION_ERRORS},
)
class RejectInterpreterView(ManageInterpreterDecisionView):
    """Pending -> REJECTED. The reason is shown to the interpreter on their latest certificate."""

    action = VerificationDecision.Action.REJECT
    serializer_class = DecisionReasonRequiredSerializer


@extend_schema(
    tags=["Manage"],
    summary="Deactivate an interpreter (stops new requests immediately; reason required)",
    request=DecisionReasonRequiredSerializer,
    responses={200: ManageInterpreterDetailSerializer, **DECISION_ERRORS},
)
class DeactivateInterpreterView(ManageInterpreterDecisionView):
    """APPROVED -> DEACTIVATED, e.g. a lapsed certificate or a concern raised. They can still sign in."""

    action = VerificationDecision.Action.DEACTIVATE
    serializer_class = DecisionReasonRequiredSerializer


@extend_schema(
    tags=["Manage"],
    summary="Reactivate a deactivated interpreter",
    request=DecisionReasonOptionalSerializer,
    responses={200: ManageInterpreterDetailSerializer, **DECISION_ERRORS},
)
class ReactivateInterpreterView(ManageInterpreterDecisionView):
    """DEACTIVATED -> APPROVED. The interpreter sets themselves available again when ready."""

    action = VerificationDecision.Action.REACTIVATE


# ---- V2-021 availability schedule (new) ----


def get_interpreter_profile(user):
    """The signed-in interpreter's profile. Other roles have no schedule."""
    if user.role != get_user_model().Role.INTERPRETER:
        raise PermissionDenied("Only interpreters have an availability schedule.")
    profile, _ = InterpreterProfile.objects.get_or_create(user=user)
    return profile


def parse_editable_date(value):
    """A YYYY-MM-DD date from the URL. Past dates cannot be changed."""
    try:
        the_date = date.fromisoformat(value)
    except ValueError:
        raise ValidationError({"date": "Use the format YYYY-MM-DD."}) from None
    if the_date < timezone.localdate():
        raise ValidationError(
            {"date": "You cannot change availability for a past date."}
        )
    return the_date


@extend_schema(
    tags=["Interpreter Availability"],
    summary="Get the availability schedule for one week",
    description=(
        "Returns the 7 days (Monday to Sunday) of the week that contains week_start. "
        "Defaults to the current week. Each day says whether its hours come from the "
        "default week ('default') or from a change for that one date ('exception')."
    ),
    parameters=[WeekQuerySerializer],
    responses=WeekScheduleSerializer,
)
class WeeklyScheduleView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsInterpreter)

    def get(self, request):
        profile = get_interpreter_profile(request.user)

        query = WeekQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)

        any_day = query.validated_data.get("week_start") or timezone.localdate()
        week_start = monday_of(any_day)

        data = {
            "week_start": week_start,
            "week_end": week_start + timedelta(days=6),
            "days": week_schedule(profile, week_start),
        }
        return Response(WeekScheduleSerializer(data).data)


@extend_schema(
    tags=["Interpreter Availability"],
    summary="Save the availability for one day",
    description=(
        "Saves one day from the schedule screen. The date is in the URL (YYYY-MM-DD).\n\n"
        "- `repeat_weekly: false` (default): changes only that date.\n"
        "- `repeat_weekly: true`: changes that weekday in the default week, so every "
        "future week uses it (a change saved earlier for this one date is removed).\n"
        "- `is_available: false` means unavailable all day (times are ignored).\n\n"
        "Past dates cannot be changed. The change applies to the very next routing decision."
    ),
    request=DayUpdateSerializer,
    responses=DayScheduleSerializer,
)
class DayAvailabilityView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsInterpreter)

    def patch(self, request, day):
        profile = get_interpreter_profile(request.user)

        the_date = parse_editable_date(day)

        serializer = DayUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        values = {
            "is_available": data["is_available"],
            "start_time": data["start_time"],
            "end_time": data["end_time"],
        }

        with transaction.atomic():
            if data["repeat_weekly"]:
                # Change the default week for this weekday ...
                WeeklyAvailability.objects.update_or_create(
                    interpreter=profile,
                    weekday=the_date.weekday(),
                    defaults=values,
                )
                # ... and drop any one-off change for this date, which would
                # otherwise hide the new default.
                DateException.objects.filter(
                    interpreter=profile, date=the_date
                ).delete()
            else:
                # Change only this date.
                DateException.objects.update_or_create(
                    interpreter=profile,
                    date=the_date,
                    defaults=values,
                )

        updated_day = week_schedule(profile, monday_of(the_date))[the_date.weekday()]
        return Response(DayScheduleSerializer(updated_day).data)


def status_payload(profile):
    """The dashboard status for this interpreter, using the same rule as routing."""
    reason = unavailable_reason(profile)
    return AvailabilityStatusSerializer(
        {
            "is_available": profile.is_available,
            "available_now": reason is None,
            "reason": reason,
        }
    ).data


class AvailabilityStatusView(APIView):
    """The dashboard control (MOB-01 to MOB-04): read the status, flip the switch."""

    permission_classes = (permissions.IsAuthenticated, IsInterpreter)

    @extend_schema(
        tags=["Interpreter Availability"],
        summary="Get the real-time availability status",
        description=(
            "is_available is the dashboard switch. available_now says whether she can "
            "be offered a request at this very moment (switch AND schedule), and reason "
            "says why not: not_approved, switched_off, day_off or outside_hours. "
            "Poll this to keep the dashboard indicator correct."
        ),
        responses=AvailabilityStatusSerializer,
    )
    def get(self, request):
        profile = get_interpreter_profile(request.user)
        return Response(status_payload(profile))

    @extend_schema(
        tags=["Interpreter Availability"],
        summary="Switch availability on or off",
        description=(
            "Sets the dashboard switch. Turning it on needs an APPROVED profile. "
            "The change applies to the very next routing decision."
        ),
        request=AvailabilityStatusUpdateSerializer,
        responses=AvailabilityStatusSerializer,
    )
    def patch(self, request):
        profile = get_interpreter_profile(request.user)

        serializer = AvailabilityStatusUpdateSerializer(
            data=request.data, context={"profile": profile}
        )
        serializer.is_valid(raise_exception=True)

        profile.is_available = serializer.validated_data["is_available"]
        profile.save(update_fields=["is_available", "updated_at"])
        return Response(status_payload(profile))


@extend_schema(
    tags=["Interpreter Availability"],
    summary="List the one-off date changes for a month",
    description=(
        "The dots on the Exceptions calendar. month is YYYY-MM (default: this month). "
        "kind is 'unavailable' (unavailable all day) or 'modified_hours'. "
        "To add or edit a date, use PATCH .../days/<date>/ with repeat_weekly false."
    ),
    parameters=[MonthQuerySerializer],
    responses=MonthExceptionsSerializer,
)
class ExceptionListView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsInterpreter)

    def get(self, request):
        profile = get_interpreter_profile(request.user)

        query = MonthQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)

        month = query.validated_data.get("month")
        if month:
            year, number = (int(part) for part in month.split("-"))
            first_day = date(year, number, 1)
        else:
            first_day = timezone.localdate().replace(day=1)

        data = {
            "month": first_day.strftime("%Y-%m"),
            "exceptions": month_exceptions(profile, first_day),
        }
        return Response(MonthExceptionsSerializer(data).data)


@extend_schema(
    tags=["Interpreter Availability"],
    summary="Remove the change for one date",
    description=(
        "The Remove link on the Exceptions card. That date goes back to the default "
        "week. Past dates cannot be changed. Returns 404 if no change is saved for "
        "that date."
    ),
    responses={204: None},
)
class ExceptionDetailView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsInterpreter)

    def delete(self, request, day):
        profile = get_interpreter_profile(request.user)
        the_date = parse_editable_date(day)

        deleted, _ = DateException.objects.filter(
            interpreter=profile, date=the_date
        ).delete()
        if not deleted:
            raise NotFound("No change is saved for this date.")
        return Response(status=204)


class AvailabilityPeriodViewSet(viewsets.ModelViewSet):
    serializer_class = AvailabilityPeriodSerializer
    permission_classes = [permissions.IsAuthenticated, IsInterpreter]

    def get_queryset(self):
        # Users can only view and manage their own availability
        return AvailabilityPeriod.objects.filter(interpreter=self.request.user)

    def perform_create(self, serializer):
        # Automatically attach the logged-in user
        serializer.save(interpreter=self.request.user)


@extend_schema(
    summary="List the specialisations an interpreter can choose from",
    responses=inline_serializer(
        "SpecialisationOption",
        {"value": serializers.CharField(), "label": serializers.CharField()},
        many=True,
    ),
)
class SpecialisationLibraryView(APIView):
    """Public: the sign-up form needs it before anyone is logged in."""

    permission_classes = (permissions.AllowAny,)
    authentication_classes = ()

    def get(self, request):
        return Response(
            [
                {"value": v, "label": label}
                for v, label in library.SPECIALISATION_LIBRARY
            ]
        )


# --- NEW: Scheduled Sessions ---


class CreateScheduledSessionView(generics.CreateAPIView):
    serializer_class = ScheduledSessionSerializer
    permission_classes = [permissions.IsAuthenticated]

    def perform_create(self, serializer):
        data = serializer.validated_data
        # Attach the currently logged-in user as the deaf_user; staff bookings also belong to their institution.
        with transaction.atomic():
            # Presses of Save that arrive together queue up on this lock, so the clash check below sees
            # the booking the first press made.
            get_user_model().objects.select_for_update().get(pk=self.request.user.pk)
            try:
                scheduling.ensure_no_clash(
                    self.request.user, data["date"], data["time"], data["duration"]
                )
            except scheduling.BookingNotAvailable as error:
                raise ValidationError({"time": str(error)}) from None
            # Institution billing (batch 3): no new bookings while the institution is limited. Bookings
            # made earlier are honoured.
            try:
                ensure_may_start(user_institution(self.request.user), emergency=False)
            except BillingBlocked as blocked:
                raise PermissionDenied(
                    {"detail": blocked.message, "code": blocked.code}
                ) from None
            # A long booking becomes blocks of at most 2 hours, each its own session with its own interpreter.
            blocks = scheduling.split_into_blocks(
                data["date"], data["time"], data["duration"]
            )
            group = uuid.uuid4() if len(blocks) > 1 else None
            institution = user_institution(self.request.user)
            sessions = []
            for number, (day, at, minutes) in enumerate(blocks, start=1):
                extra = {"date": day, "time": at, "duration": minutes}
                if group:
                    extra.update(
                        booking_group=group,
                        block_number=number,
                        block_count=len(blocks),
                    )
                if number == 1:
                    session = serializer.save(
                        deaf_user=self.request.user, institution=institution, **extra
                    )
                else:
                    session = ScheduledSession.objects.create(
                        deaf_user=self.request.user,
                        institution=institution,
                        session_type=session.session_type,
                        custom_session_type=session.custom_session_type,
                        **extra,
                    )
                sessions.append(session)
        self.blocks = sessions
        # Offer each block to the interpreters who are free for it. Nobody being free yet is fine: it
        # stays pending and is offered again when someone is, or an admin assigns it.
        for block in sessions:
            scheduling.offer_session(block)
        # Tell the booker until when they can cancel or change it (V2-051).
        scheduling.tell_booker_how_to_change(sessions[0])

    def create(self, request, *args, **kwargs):
        response = super().create(request, *args, **kwargs)
        # The first block's fields stay at the top (the app already reads them); every block is listed too.
        response.data["blocks"] = ScheduledSessionSerializer(
            self.blocks, many=True, context=self.get_serializer_context()
        ).data
        return response


class ListMyScheduledSessionsView(generics.ListAPIView):
    serializer_class = ScheduledSessionSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return (
            ScheduledSession.objects.filter(
                deaf_user=self.request.user, date__gte=date.today()
            )
            .exclude(status=ScheduledSession.Status.CANCELLED)
            .select_related("interpreter__user")
            .order_by("date", "time")
        )


class InterpreterBookedSessionListView(generics.ListAPIView):
    """GET /api/v1/interpreters/booked-sessions/: the bookings still to come that are yours to
    answer or that you have confirmed, soonest first. Each has a `my_state`: "offered" (waiting for
    your answer) or "confirmed". Cancelled bookings and ones whose time has passed are left out."""

    serializer_class = BookedSessionSerializer
    permission_classes = [permissions.IsAuthenticated, IsInterpreter]
    pagination_class = None

    def get_queryset(self):
        profile = InterpreterProfile.objects.filter(user=self.request.user).first()
        if profile is None:
            return ScheduledSession.objects.none()
        mine = Q(interpreter=profile, status=ScheduledSession.Status.CONFIRMED) | Q(
            status=ScheduledSession.Status.PENDING,
            offers__interpreter=profile,
            offers__outcome=ScheduledSessionOffer.Outcome.PENDING,
        )
        now = timezone.localtime()
        today = now.date()
        mine_now = ScheduledSession.objects.filter(
            mine, date__gte=today - timedelta(days=1)
        ).distinct()
        # Not started yet, or confirmed and still inside its join window (so "Join call" stays).
        shown = [
            booking
            for booking in mine_now.select_related("deaf_user__photo").order_by(
                "date", "time"
            )
            if (
                booking.starts_at > now
                if booking.status == ScheduledSession.Status.PENDING
                else (
                    not booking.no_show
                    and now <= booking.ends_at + scheduling.JOIN_LATE
                )
            )
        ]
        return shown[:50]


def _answer(request, pk, action):
    """Run one of the scheduling answers for the signed-in interpreter and return the booking."""
    profile = get_object_or_404(InterpreterProfile, user=request.user)
    get_object_or_404(ScheduledSession, pk=pk)
    try:
        session = action(pk, profile)
    except scheduling.BookingNotAvailable as error:
        raise ValidationError({"detail": str(error)}) from None
    return Response(BookedSessionSerializer(session, context={"request": request}).data)


class BookedSessionAcceptView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsInterpreter]

    @extend_schema(
        tags=["Interpreter"],
        summary="Accept a booked session",
        request=None,
        responses={200: BookedSessionSerializer},
    )
    def post(self, request, pk):
        return _answer(request, pk, scheduling.accept_offer)


class BookedSessionDeclineView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsInterpreter]

    @extend_schema(
        tags=["Interpreter"],
        summary="Decline a booked session",
        request=None,
        responses={200: BookedSessionSerializer},
    )
    def post(self, request, pk):
        return _answer(request, pk, scheduling.decline_offer)


class BookedSessionReleaseView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsInterpreter]

    @extend_schema(
        tags=["Interpreter"],
        summary="Give back a booked session you had confirmed",
        description="The booking goes back out to the other interpreters and the person who booked is told.",
        request=None,
        responses={200: BookedSessionSerializer},
    )
    def post(self, request, pk):
        return _answer(request, pk, scheduling.release_session)


class CancelScheduledSessionSerializer(serializers.Serializer):
    all_blocks = serializers.BooleanField(
        required=False,
        default=False,
        help_text="For a long booking made of several blocks: cancel every block, not just this one.",
    )


class CancelScheduledSessionView(APIView):
    """The person who booked takes the booking back."""

    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        tags=["Interpreter"],
        summary="Cancel a session I booked",
        description="Send all_blocks=true to cancel every block of a long booking at once (all or nothing).",
        request=CancelScheduledSessionSerializer,
        responses={200: ScheduledSessionSerializer},
    )
    def post(self, request, pk):
        get_object_or_404(ScheduledSession, pk=pk, deaf_user=request.user)
        options = CancelScheduledSessionSerializer(data=request.data)
        options.is_valid(raise_exception=True)
        try:
            if options.validated_data["all_blocks"]:
                blocks = scheduling.cancel_booking(pk, request.user)
                session = next((b for b in blocks if b.pk == pk), blocks[0])
            else:
                blocks = [scheduling.cancel_session(pk, request.user)]
                session = blocks[0]
        except scheduling.BookingNotAvailable as error:
            raise ValidationError({"detail": str(error)}) from None
        data = ScheduledSessionSerializer(session).data
        data["cancelled_blocks"] = len(blocks)
        return Response(data)


class RescheduleSerializer(serializers.Serializer):
    date = serializers.DateField()
    time = serializers.TimeField()
    duration = serializers.IntegerField(
        required=False,
        min_value=15,
        max_value=480,
        help_text="Minutes. Leave out to keep the current length.",
    )


class RescheduleScheduledSessionView(APIView):
    """The person who booked moves the booking to another time (V2-051)."""

    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        tags=["Interpreter"],
        summary="Move a session I booked to another time",
        description=(
            "Allowed until BOOKING_CHANGE_NOTICE_HOURS before the start (see change_deadline). The "
            "interpreter keeps it if they are free at the new time; otherwise it is offered again."
        ),
        request=RescheduleSerializer,
        responses={200: ScheduledSessionSerializer},
    )
    def post(self, request, pk):
        booking = get_object_or_404(ScheduledSession, pk=pk, deaf_user=request.user)
        body = RescheduleSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        data = body.validated_data
        try:
            session = scheduling.reschedule_session(
                pk,
                request.user,
                day=data["date"],
                at=data["time"],
                duration=data.get("duration", booking.duration),
            )
        except scheduling.BookingNotAvailable as error:
            raise ValidationError({"detail": str(error)}) from None
        return Response(ScheduledSessionSerializer(session).data)


class StartBookedSessionCallView(APIView):
    """Open the call for a booking. The booker and the confirmed interpreter both use this."""

    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        tags=["Interpreter"],
        summary="Open the call for a booked session",
        description="Returns the live request id both people join. Allowed from 10 minutes before the start.",
        request=None,
        responses={
            200: inline_serializer(
                "StartedCall", {"request_id": serializers.IntegerField()}
            )
        },
    )
    def post(self, request, pk):
        # Anyone who is not on this booking gets 404, so they cannot tell it exists.
        get_object_or_404(
            ScheduledSession.objects.filter(
                Q(deaf_user=request.user) | Q(interpreter__user=request.user)
            ),
            pk=pk,
        )

        try:
            call = scheduling.start_call(pk, request.user)
        except scheduling.BookingNotAvailable as error:
            body = {"detail": str(error)}
            if error.code:
                body["code"] = error.code
            raise ValidationError(body) from None
        return Response({"request_id": call.pk})


@extend_schema(
    tags=["Interpreter Sessions"],
    summary="Get interpreter session history",
    description=(
        "Returns sessions assigned to the authenticated interpreter, "
        "including upcoming, completed, cancelled and failed sessions."
    ),
    responses={200: InterpreterSessionHistorySerializer(many=True)},
)
class InterpreterSessionHistoryView(generics.ListAPIView):
    """
    GET /api/v1/interpreters/sessions/history/

    Returns sessions assigned to the authenticated interpreter.
    Only assigned, completed, cancelled and failed requests are included.
    """

    serializer_class = InterpreterSessionHistorySerializer
    permission_classes = (
        permissions.IsAuthenticated,
        IsInterpreter,
    )
    pagination_class = None

    def get_queryset(self):
        profile = get_interpreter_profile(self.request.user)

        return (
            ServiceRequest.objects.filter(
                interpreter=profile,
                status__in=[
                    ServiceRequest.Status.ASSIGNED,
                    ServiceRequest.Status.COMPLETED,
                    ServiceRequest.Status.CANCELLED,
                    ServiceRequest.Status.FAILED,
                ],
            )
            .select_related("requester", "video_session", "scheduled_session")
            .order_by("-created_at", "-id")
        )
