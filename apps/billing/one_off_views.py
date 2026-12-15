"""Card G endpoints: the landing page's "Book an interpreter" form and the organisation's booking link (no
sign-in for either), and SignConnect administrators' review of the requests (one_off.py)."""

from datetime import datetime

from django.conf import settings
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers, status
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import IsAdminRole
from apps.realtime.ice import ice_servers
from apps.service_requests.call_tokens import create_call_token, room_name
from apps.wallet.serializers import phone_digits

from . import one_off
from .models import OneOffBooking

TAGS = ["Billing"]


def _session_types():
    from apps.interpreters.models import ScheduledSession

    return ScheduledSession.SessionType.choices


class OneOffRequestSerializer(serializers.Serializer):
    organisation_name = serializers.CharField(max_length=200)
    tin = serializers.CharField(max_length=20, required=False, allow_blank=True, default="")
    contact_name = serializers.CharField(max_length=150)
    email = serializers.EmailField()
    phone = serializers.CharField(max_length=20)
    date = serializers.DateField()
    time = serializers.TimeField()
    duration = serializers.ChoiceField(choices=one_off.DURATIONS)
    session_type = serializers.ChoiceField(choices=())
    note = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["session_type"].choices = _session_types()

    def validate_phone(self, value):
        return phone_digits(value)

    def validate(self, attrs):
        starts = timezone.make_aware(datetime.combine(attrs["date"], attrs["time"]))
        if starts <= timezone.now():
            raise serializers.ValidationError({"date": ["Choose a date and time in the future."]})
        for field in ("organisation_name", "contact_name"):
            if not attrs[field].strip():
                raise serializers.ValidationError({field: ["This field may not be blank."]})
        return attrs


class OneOffBookingSerializer(serializers.ModelSerializer):
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    description = serializers.SerializerMethodField()
    invoice_number = serializers.CharField(source="invoice.number", default="", read_only=True)
    invoice_status = serializers.CharField(source="invoice.status", default="", read_only=True)
    reviewed_by_name = serializers.CharField(source="reviewed_by.full_name", default="", read_only=True)
    link = serializers.SerializerMethodField()

    class Meta:
        model = OneOffBooking
        fields = (
            "id",
            "organisation_name",
            "tin",
            "contact_name",
            "email",
            "phone",
            "date",
            "time",
            "duration",
            "session_type",
            "note",
            "rate",
            "price",
            "status",
            "status_label",
            "description",
            "decline_reason",
            "invoice_number",
            "invoice_status",
            "link",
            "reviewed_by_name",
            "reviewed_at",
            "confirmed_at",
            "created_at",
        )

    def get_description(self, booking):
        return one_off.describe(booking)

    def get_link(self, booking):
        """The organisation's booking page, so an administrator can send it again."""
        return one_off.booking_link(booking) if booking.access_code else ""


class OneOffRateView(APIView):
    """The landing page's form: the price per minute, the lengths and the session types."""

    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(tags=TAGS, summary="Price and choices for a one-off booking", responses={200: OpenApiTypes.OBJECT})
    def get(self, request):
        return Response(
            {
                "rate": one_off.rate(),
                "durations": list(one_off.DURATIONS),
                "session_types": [{"value": value, "label": label} for value, label in _session_types()],
            }
        )


class OneOffRequestView(APIView):
    """Send a one-off booking request (no account needed). SignConnect reviews it and emails an invoice."""

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_scope = "one_off_booking"

    @extend_schema(tags=TAGS, summary="Ask for an interpreter (one-off booking)", request=OneOffRequestSerializer,
                   responses={201: OpenApiTypes.OBJECT})
    def post(self, request):
        serializer = OneOffRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        booking = one_off.request(serializer.validated_data)
        return Response(
            {"id": booking.pk, "price": booking.price, "rate": booking.rate, "description": one_off.describe(booking)},
            status=status.HTTP_201_CREATED,
        )


class AdminOneOffListView(APIView):
    permission_classes = [IsAdminRole]

    @extend_schema(tags=["Billing admin"], summary="One-off booking requests",
                   parameters=[OpenApiParameter("status", str, description="requested, accepted, confirmed, declined")],
                   responses={200: OneOffBookingSerializer(many=True)})
    def get(self, request):
        rows = OneOffBooking.objects.select_related("invoice", "reviewed_by")
        wanted = request.query_params.get("status", "")
        if wanted:
            if wanted not in OneOffBooking.Status.values:
                raise ValidationError({"status": ["Use requested, accepted, confirmed or declined."]})
            rows = rows.filter(status=wanted)
        return Response(OneOffBookingSerializer(rows[:200], many=True).data)


class DeclineSerializer(serializers.Serializer):
    reason = serializers.CharField(max_length=300)


class AdminOneOffAcceptView(APIView):
    permission_classes = [IsAdminRole]

    @extend_schema(tags=["Billing admin"], summary="Accept: book the session and email the invoice and the link",
                   request=None, responses={200: OneOffBookingSerializer})
    def post(self, request, pk):
        booking = get_object_or_404(OneOffBooking, pk=pk)
        try:
            booking = one_off.accept(booking, request.user, request=request)
        except one_off.OneOffError as error:
            raise ValidationError({"detail": str(error)}) from None
        return Response(OneOffBookingSerializer(booking).data)


class AdminOneOffDeclineView(APIView):
    permission_classes = [IsAdminRole]

    @extend_schema(tags=["Billing admin"], summary="Decline, with a reason that is emailed",
                   request=DeclineSerializer, responses={200: OneOffBookingSerializer})
    def post(self, request, pk):
        booking = get_object_or_404(OneOffBooking, pk=pk)
        serializer = DeclineSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            booking = one_off.decline(booking, serializer.validated_data["reason"], request.user, request=request)
        except one_off.OneOffError as error:
            raise ValidationError({"detail": str(error)}) from None
        return Response(OneOffBookingSerializer(booking).data)


# --- the organisation's booking link (no sign-in: the code in the link is the key) ------------------------------

LINK_STATUS = {"unpaid": 402, "closed": 410, "ended": 410}


def _booking_for(code):
    return get_object_or_404(
        OneOffBooking.objects.select_related("invoice", "institution__user"),
        access_code=code,
        status__in=(OneOffBooking.Status.ACCEPTED, OneOffBooking.Status.CONFIRMED),
    )


class OneOffLinkView(APIView):
    """GET /api/v1/billing/one-off/booking/<code>/ : the booking page asks this every few seconds."""

    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(tags=TAGS, summary="The organisation's booking (from its link)",
                   responses={200: OpenApiTypes.OBJECT})
    def get(self, request, code):
        return Response(one_off.link_status(_booking_for(code)))


class OneOffJoinView(APIView):
    """POST /api/v1/billing/one-off/booking/<code>/join/ : open (or join) the call, as the organisation.

    402 unpaid, 409 not open yet / no interpreter yet, 410 over."""

    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(tags=TAGS, summary="Join the booked call (from the link)", request=None,
                   responses={200: OpenApiTypes.OBJECT})
    def post(self, request, code):
        booking = _booking_for(code)
        try:
            call, user = one_off.join(booking)
        except one_off.LinkError as error:
            code = LINK_STATUS.get(error.code, status.HTTP_409_CONFLICT)
            return Response({"detail": str(error), "code": error.code}, status=code)
        return Response(
            {
                "token": create_call_token(call, user),
                "url": settings.LIVEKIT_URL,
                "room": room_name(call),
                "ice_servers": ice_servers(),
                "name": booking.organisation_name,
            }
        )
