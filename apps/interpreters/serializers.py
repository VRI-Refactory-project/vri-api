import os
from datetime import date, datetime, timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.urls import reverse
from django.utils import timezone
from rest_framework import serializers

from apps.accounts.serializers import BaseRegistrationSerializer
from apps.service_requests.models import ServiceRequest
from apps.users.photos import photo_path

from . import scheduling
from . import specialisations as library
from .models import (
    AvailabilityPeriod,
    CertificationDocument,
    InterpreterAvailability,
    InterpreterProfile,
    ScheduledSession,
    VerificationDecision,
    VerificationStatus,
)

# The certificate types the sign-up form offers. Keep in step with CERTIFICATE_TYPES in
# vri-web/src/pages/registration/certificateValidation.ts.
CERTIFICATE_TYPES = (
    "Uganda Sign Language interpreter certificate",
    "Diploma in sign language interpretation",
    "Degree in sign language interpretation",
    "Other",
)
MAX_CERTIFICATE_BYTES = 10 * 1024 * 1024
# The first bytes of each allowed file type, so a renamed file (virus.exe -> cert.pdf) is refused.
FILE_SIGNATURES = {
    "pdf": (b"%PDF-",),
    "jpg": (b"\xff\xd8\xff",),
    "jpeg": (b"\xff\xd8\xff",),
    "png": (b"\x89PNG\r\n\x1a\n",),
}


class CertificationDocumentSerializer(serializers.ModelSerializer):
    certificate_type = serializers.ChoiceField(choices=CERTIFICATE_TYPES)

    def validate_document(self, upload):
        extension = os.path.splitext(upload.name)[1].lstrip(".").lower()
        if extension not in FILE_SIGNATURES:
            raise serializers.ValidationError("Upload a PDF, JPG or PNG file.")
        if upload.size > MAX_CERTIFICATE_BYTES:
            raise serializers.ValidationError("The file is larger than 10 MB.")
        head = upload.read(8)
        upload.seek(0)
        if not head.startswith(FILE_SIGNATURES[extension]):
            raise serializers.ValidationError(
                "This file does not look like a real " + extension.upper() + " file."
            )
        return upload

    class Meta:
        model = CertificationDocument
        fields = (
            "id",
            "document",
            "document_name",
            "certificate_type",
            "issuing_organisation",
            "uploaded_at",
            "rejection_reason",
        )
        extra_kwargs = {
            "issuing_organisation": {"required": True, "allow_blank": False},
        }
        read_only_fields = (
            "id",
            "document_name",
            "uploaded_at",
            "rejection_reason",
        )

    def create(self, validated_data):
        # Fill document_name from the uploaded file's name
        if "document" in validated_data:
            validated_data["document_name"] = validated_data["document"].name
        return super().create(validated_data)


class SpecialisationListField(serializers.ListField):
    """A list of values from the specialisation library. Duplicates are dropped."""

    def __init__(self, **kwargs):
        kwargs.setdefault(
            "child", serializers.ChoiceField(choices=library.SPECIALISATION_LIBRARY)
        )
        kwargs.setdefault("allow_empty", False)
        super().__init__(**kwargs)

    def to_internal_value(self, data):
        return library.clean_selection(super().to_internal_value(data))


def check_other_text(selected, other_text):
    if "OTHER" in selected and not (other_text or "").strip():
        raise serializers.ValidationError(
            {
                "specialisation_other": "Please specify your specialisation when 'Other' is selected."
            }
        )
    text = (other_text or "").strip()
    if "OTHER" in selected and not any(ch.isalpha() for ch in text):
        raise serializers.ValidationError(
            {"specialisation_other": "Use letters to describe your specialisation."}
        )


class InterpreterProfileSerializer(serializers.ModelSerializer):
    specialisations = SpecialisationListField(required=False)
    years_experience = serializers.IntegerField(
        min_value=0, allow_null=True, required=False
    )
    certifications = CertificationDocumentSerializer(many=True, read_only=True)
    full_name = serializers.CharField(source="user.full_name", read_only=True)
    email = serializers.EmailField(source="user.email", read_only=True)

    class Meta:
        model = InterpreterProfile
        fields = (
            "id",
            "full_name",
            "email",
            "verification_status",
            "is_available",
            "specialisation",
            "specialisations",
            "specialisation_other",
            "sign_languages",
            "working_hours_schedule",
            "years_experience",
            "certifications",
            "created_at",
        )
        read_only_fields = ("id", "verification_status", "created_at")

    def validate_is_available(self, value):
        # self.instance is the profile being updated
        if value and (
            self.instance is None
            or self.instance.verification_status != VerificationStatus.APPROVED
        ):
            raise serializers.ValidationError(
                "You can only set yourself available after your profile is approved."
            )
        return value

    def validate_years_experience(self, value):
        if isinstance(value, (bool, float)):
            raise serializers.ValidationError("Use a whole number of years.")
        return value

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data["specialisations"] = instance.all_specialisations()
        data["years_experience"] = self._current_experience(instance)
        return data

    def _current_experience(self, instance):
        base = instance.years_experience_value
        if base is None:
            return None
        elapsed = 0
        if instance.years_experience_set_at is not None:
            start = timezone.localtime(instance.years_experience_set_at).date()
            today = timezone.localdate()
            elapsed = today.year - start.year
            try:
                anniversary = start.replace(year=today.year)
            except ValueError:  # February 29 in a non-leap year.
                anniversary = start.replace(year=today.year, day=28)
            if today < anniversary:
                elapsed -= 1
        return base + elapsed

    def update(self, instance, validated_data):
        experience = validated_data.pop("years_experience", serializers.empty)
        if experience is not serializers.empty:
            instance.years_experience_value = experience
            instance.years_experience_set_at = (
                timezone.now() if experience is not None else None
            )
        instance = super().update(instance, validated_data)
        if experience is not serializers.empty:
            instance.save(
                update_fields=["years_experience_value", "years_experience_set_at"]
            )
        return instance

    def validate(self, attrs):
        # The old single `specialisation` field still works: it becomes a one-item list.
        if "specialisations" not in attrs and "specialisation" in attrs:
            attrs["specialisations"] = [attrs["specialisation"]]
        if "specialisations" in attrs:
            attrs["specialisation"] = library.primary_for(attrs["specialisations"])
            selected = attrs["specialisations"]
        else:
            selected = self.instance.all_specialisations() if self.instance else []
        specialisation_other = attrs.get(
            "specialisation_other",
            getattr(self.instance, "specialisation_other", ""),
        )
        check_other_text(selected, specialisation_other)
        return attrs


class InterpreterAvailabilitySerializer(serializers.ModelSerializer):
    class Meta:
        model = InterpreterAvailability
        fields = (
            "id",
            "start_at",
            "end_at",
            "created_at",
            "updated_at",
        )
        read_only_fields = ("id", "created_at", "updated_at")

    def validate(self, attrs):
        start_at = attrs.get(
            "start_at",
            self.instance.start_at if self.instance else None,
        )
        end_at = attrs.get(
            "end_at",
            self.instance.end_at if self.instance else None,
        )

        if start_at and end_at and end_at <= start_at:
            raise serializers.ValidationError(
                {"end_at": "End time must be later than start time."}
            )

        if start_at and end_at:
            profile = self.context["availability_profile"]
            overlapping = InterpreterAvailability.objects.filter(
                interpreter=profile,
                start_at__lt=end_at,
                end_at__gt=start_at,
            )

            if self.instance:
                overlapping = overlapping.exclude(pk=self.instance.pk)

            if overlapping.exists():
                raise serializers.ValidationError(
                    {
                        "non_field_errors": [
                            "This period overlaps an existing availability period."
                        ]
                    }
                )

        return attrs


class InterpreterRegistrationSerializer(BaseRegistrationSerializer):
    """V2-003 step 1: account details.

    An email is required (certification results are sent to it). The account starts
    INACTIVE / pending review: the profile is created with the default verification status,
    so the interpreter cannot receive requests until an admin approves them.
    """

    role = get_user_model().Role.INTERPRETER
    email_required = True
    # The sign-up form sends `specialisations` (a list from the library). The old single
    # `specialisation` is still accepted.
    specialisations = SpecialisationListField(required=False)
    specialisation = serializers.ChoiceField(
        choices=library.SPECIALISATION_LIBRARY,
        required=False,
        write_only=True,
    )
    specialisation_other = serializers.CharField(
        max_length=100, required=False, allow_blank=True, write_only=True
    )

    def validate(self, attrs):
        attrs = super().validate(attrs)
        selected = attrs.get("specialisations")
        if not selected:
            selected = (
                [attrs["specialisation"]]
                if attrs.get("specialisation")
                else ["GENERAL"]
            )
        check_other_text(selected, attrs.get("specialisation_other"))
        attrs["specialisations"] = selected
        return attrs

    def create_profile(self, user, validated_data):
        selected = validated_data["specialisations"]
        InterpreterProfile.objects.create(
            user=user,
            specialisations=selected,
            specialisation=library.primary_for(selected),
            specialisation_other=(
                validated_data.get("specialisation_other") or ""
            ).strip(),
        )


# --- V2-045: admin verification (read side) ---


class VerificationDecisionSerializer(serializers.ModelSerializer):
    admin_name = serializers.CharField(source="admin.full_name", read_only=True)

    class Meta:
        model = VerificationDecision
        fields = (
            "id",
            "action",
            "reason",
            "previous_status",
            "new_status",
            "admin",
            "admin_name",
            "created_at",
        )
        read_only_fields = fields


class ManageCertificationSerializer(serializers.ModelSerializer):
    """A certificate as an admin sees it. `file_url` is the protected download endpoint, never a public file path."""

    file_url = serializers.SerializerMethodField()

    class Meta:
        model = CertificationDocument
        fields = (
            "id",
            "document_name",
            "certificate_type",
            "issuing_organisation",
            "uploaded_at",
            "rejection_reason",
            "file_url",
        )
        read_only_fields = fields

    def get_file_url(self, obj) -> str:
        url = reverse(
            "manage-interpreters:certification-file",
            args=[obj.interpreter_id, obj.pk],
        )
        request = self.context.get("request")
        return request.build_absolute_uri(url) if request else url


class ManageInterpreterListSerializer(serializers.ModelSerializer):
    """One row of the verification queue."""

    user_id = serializers.IntegerField(source="user.id", read_only=True)
    full_name = serializers.CharField(source="user.full_name", read_only=True)
    phone_number = serializers.CharField(
        source="user.phone_number",
        read_only=True,
    )
    email = serializers.EmailField(source="user.email", read_only=True)
    certification_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = InterpreterProfile
        fields = (
            "id",
            "user_id",
            "full_name",
            "phone_number",
            "email",
            "verification_status",
            "specialisation",
            "certification_count",
            "created_at",
        )
        read_only_fields = fields


class ManageInterpreterDetailSerializer(ManageInterpreterListSerializer):
    """The review page: the interpreter, their certificates and every decision made so far."""

    certifications = ManageCertificationSerializer(many=True, read_only=True)
    decisions = VerificationDecisionSerializer(many=True, read_only=True)

    class Meta(ManageInterpreterListSerializer.Meta):
        fields = (
            *ManageInterpreterListSerializer.Meta.fields,
            "is_available",
            "certifications",
            "decisions",
        )
        read_only_fields = fields


# --- V2-045: admin verification (decisions) ---------------------------------------------------


class DecisionReasonOptionalSerializer(serializers.Serializer):
    reason = serializers.CharField(
        required=False, allow_blank=True, max_length=2000, default=""
    )


class DecisionReasonRequiredSerializer(serializers.Serializer):
    reason = serializers.CharField(
        max_length=2000,
        help_text="Shown to the interpreter (for a rejection) and kept in the audit log.",
    )


# ---- V2-021 availability schedule (new) ----


class WeekQuerySerializer(serializers.Serializer):
    """The ?week_start= value. Any date inside the week works (YYYY-MM-DD)."""

    week_start = serializers.DateField(required=False)


class DayScheduleSerializer(serializers.Serializer):
    """One day on the schedule screen (weekday: 0 = Monday ... 6 = Sunday)."""

    date = serializers.DateField()
    weekday = serializers.IntegerField()
    is_available = serializers.BooleanField()
    start_time = serializers.TimeField(allow_null=True)
    end_time = serializers.TimeField(allow_null=True)
    source = serializers.ChoiceField(choices=["default", "exception"])


class WeekScheduleSerializer(serializers.Serializer):
    week_start = serializers.DateField()
    week_end = serializers.DateField()
    days = DayScheduleSerializer(many=True)


class DayUpdateSerializer(serializers.Serializer):
    """What the pencil card sends when the interpreter saves one day.

    repeat_weekly False (the default): change only that date.
    repeat_weekly True: change that weekday in the default week.
    """

    is_available = serializers.BooleanField()
    start_time = serializers.TimeField(required=False, allow_null=True)
    end_time = serializers.TimeField(required=False, allow_null=True)
    repeat_weekly = serializers.BooleanField(default=False)

    def validate(self, attrs):
        if attrs["is_available"]:
            start = attrs.get("start_time")
            end = attrs.get("end_time")
            if start is None or end is None:
                raise serializers.ValidationError(
                    "start_time and end_time are required when you are available."
                )
            if end <= start:
                raise serializers.ValidationError(
                    {"end_time": "End time must be after start time."}
                )
        else:
            # Unavailable all day: no hours to store.
            attrs["start_time"] = None
            attrs["end_time"] = None
        return attrs


class AvailabilityStatusSerializer(serializers.Serializer):
    """What the dashboard shows.

    is_available: the dashboard switch.
    available_now: can she be offered a request at this very moment?
    reason: why not (null when available_now is true).
    """

    is_available = serializers.BooleanField()
    available_now = serializers.BooleanField()
    reason = serializers.ChoiceField(
        choices=["not_approved", "switched_off", "day_off", "outside_hours"],
        allow_null=True,
    )


class AvailabilityStatusUpdateSerializer(serializers.Serializer):
    """What the dashboard sends to flip the switch."""

    is_available = serializers.BooleanField()

    def validate_is_available(self, value):
        profile = self.context["profile"]
        if value and profile.verification_status != VerificationStatus.APPROVED:
            raise serializers.ValidationError(
                "You can only set yourself available after your profile is approved."
            )
        return value


class MonthQuerySerializer(serializers.Serializer):
    """The ?month= value, like 2026-10. Defaults to the current month."""

    month = serializers.RegexField(regex=r"^20\d{2}-(0[1-9]|1[0-2])$", required=False)


class ExceptionSerializer(serializers.Serializer):
    """One one-off date on the Exceptions calendar.

    kind: "unavailable" (red dot) or "modified_hours" (teal dot).
    """

    date = serializers.DateField()
    is_available = serializers.BooleanField()
    start_time = serializers.TimeField(allow_null=True)
    end_time = serializers.TimeField(allow_null=True)
    kind = serializers.ChoiceField(choices=["unavailable", "modified_hours"])


class MonthExceptionsSerializer(serializers.Serializer):
    month = serializers.CharField()
    exceptions = ExceptionSerializer(many=True)


class AvailabilityPeriodSerializer(serializers.ModelSerializer):
    class Meta:
        model = AvailabilityPeriod
        fields = [
            "id",
            "resource",
            "start_time",
            "end_time",
            "is_active",
        ]
        read_only_fields = ["id", "resource", "is_active"]

    def validate_start_time(self, value):
        if value < timezone.now():
            raise serializers.ValidationError("Start time cannot be in the past.")
        return value

    def validate(self, data):
        start_time = data.get(
            "start_time",
            self.instance.start_time if self.instance else None,
        )
        end_time = data.get(
            "end_time",
            self.instance.end_time if self.instance else None,
        )

        if start_time is not None and end_time is not None:
            if start_time >= end_time:
                raise serializers.ValidationError(
                    {"end_time": "End time must be after start time."}
                )

            instance = AvailabilityPeriod(
                resource=self.context["request"].user,
                start_time=start_time,
                end_time=end_time,
            )

            try:
                instance.clean()
            except DjangoValidationError as exc:
                raise serializers.ValidationError(
                    exc.message_dict if hasattr(exc, "message_dict") else exc.messages
                ) from exc

        return data


# --- NEW: Scheduled Sessions ---


def interpreters_needed(duration) -> int:
    """Each booked session is one block of at most 2 hours, with one interpreter. Kept for the apps."""
    return 1


class ScheduledSessionSerializer(serializers.ModelSerializer):
    # One interpreter per session: long bookings are split into 2-hour blocks (scheduling.split_into_blocks).
    interpreters_needed = serializers.SerializerMethodField()

    def get_interpreters_needed(self, obj) -> int:
        return interpreters_needed(obj.duration)

    class Meta:
        model = ScheduledSession
        fields = [
            "id",
            "date",
            "time",
            "duration",
            "interpreters_needed",
            "session_type",
            "custom_session_type",
            "status",
            "interpreter_name",
            "confirmed_at",
            "can_join",
            "wallet_message",
            "no_show",
            "can_change",
            "change_deadline",
            "change_notice_hours",
            "booking_group",
            "block_number",
            "block_count",
            "created_at",
        ]
        read_only_fields = [
            "id",
            "status",
            "interpreter_name",
            "confirmed_at",
            "can_join",
            "no_show",
            "can_change",
            "change_deadline",
            "change_notice_hours",
            "booking_group",
            "block_number",
            "block_count",
            "created_at",
        ]

    can_join = serializers.SerializerMethodField(
        help_text="True while the call can be opened: confirmed, from 10 minutes before the start."
    )

    def get_can_join(self, obj) -> bool:
        return scheduling.join_window_open(obj)

    wallet_message = serializers.SerializerMethodField(
        help_text="Set when the booker's wallet is too low for the call, so the app can ask for a top-up. "
        "Only filled in for a confirmed booking that starts within the next 24 hours."
    )

    def get_wallet_message(self, obj) -> str | None:
        if obj.status != obj.Status.CONFIRMED or obj.service_request_id is not None:
            return None
        if (
            obj.starts_at - timezone.now() > timedelta(hours=24)
            or obj.ends_at < timezone.now()
        ):
            return None
        return scheduling.wallet_shortfall(obj)

    can_change = serializers.SerializerMethodField(
        help_text="True while the booker can still cancel or move it (before change_deadline). V2-051."
    )
    change_deadline = serializers.SerializerMethodField(
        help_text="The last moment the booker can cancel or move it: change_notice_hours before the start."
    )
    change_notice_hours = serializers.SerializerMethodField(
        help_text="The notice rule (Clarification C-04): changes are allowed up to this many hours before."
    )

    def get_can_change(self, obj) -> bool:
        return scheduling.can_change(obj)

    def get_change_deadline(self, obj) -> str:
        return timezone.localtime(scheduling.change_deadline(obj)).isoformat()

    def get_change_notice_hours(self, obj) -> int:
        return scheduling.change_notice_hours()

    interpreter_name = serializers.SerializerMethodField(
        help_text="Who will interpret it. Null until an interpreter has confirmed."
    )

    def get_interpreter_name(self, obj) -> str | None:
        if obj.status == ScheduledSession.Status.CONFIRMED and obj.interpreter_id:
            return obj.interpreter.user.full_name
        return None

    def validate(self, data):
        # 1. Custom validation: Ensure "Other" has a custom text
        if data.get("session_type") == "other" and not data.get("custom_session_type"):
            raise serializers.ValidationError(
                {"custom_session_type": "Please specify your session type."}
            )

        # A booking can be several blocks long, but not without limit.
        longest = settings.BOOKING_MAX_MINUTES
        if data.get("duration") and data["duration"] > longest:
            raise serializers.ValidationError(
                {"duration": f"A booking can be at most {longest // 60} hours long."}
            )

        # 2. Ensure the date is in the future
        if data.get("date") and data.get("date") < date.today():
            raise serializers.ValidationError(
                {"date": "The date must be in the future."}
            )
        if data.get("date") and data.get("time"):
            starts = timezone.make_aware(datetime.combine(data["date"], data["time"]))
            if starts <= timezone.now():
                raise serializers.ValidationError(
                    {"time": "That time has already passed."}
                )
                raise serializers.ValidationError(
                    {"time": "That time has already passed."}
                )
            request = self.context.get("request")
            if self.instance is None and request is not None and data.get("duration"):
                try:
                    scheduling.ensure_no_clash(
                        request.user, data["date"], data["time"], data["duration"]
                    )
                except scheduling.BookingNotAvailable as error:
                    raise serializers.ValidationError({"time": str(error)}) from None

        return data


class BookedSessionSerializer(serializers.ModelSerializer):
    """A session a Deaf user booked, as an interpreter sees it: who, what kind, and when.

    Only what the dashboard needs. The Deaf user's contact details are never included.
    """

    deaf_name = serializers.CharField(source="deaf_user.full_name", read_only=True)
    deaf_photo = serializers.SerializerMethodField()
    session_type_label = serializers.SerializerMethodField()

    class Meta:
        model = ScheduledSession
        fields = [
            "id",
            "deaf_name",
            "deaf_photo",
            "date",
            "time",
            "duration",
            "interpreters_needed",
            "session_type",
            "session_type_label",
            "status",
            "my_state",
            "can_join",
        ]
        read_only_fields = fields

    interpreters_needed = serializers.SerializerMethodField()

    def get_interpreters_needed(self, obj) -> int:
        return interpreters_needed(obj.duration)

    can_join = serializers.SerializerMethodField(
        help_text="True while the call can be opened: confirmed, from 10 minutes before the start."
    )

    def get_can_join(self, obj) -> bool:
        return scheduling.join_window_open(obj)

    my_state = serializers.SerializerMethodField(
        help_text='"offered" while it waits for your answer, "confirmed" once it is yours.'
    )

    def get_my_state(self, obj) -> str:
        profile = getattr(self.context.get("request").user, "interpreter_profile", None)
        return (
            "confirmed" if profile and obj.interpreter_id == profile.pk else "offered"
        )

    def get_deaf_photo(self, obj) -> str | None:
        return photo_path(obj.deaf_user)

    def get_session_type_label(self, obj) -> str:
        """e.g. "Medical / Healthcare", or the person's own words when they chose Other."""
        if (
            obj.session_type == ScheduledSession.SessionType.OTHER
            and obj.custom_session_type
        ):
            return obj.custom_session_type
        return obj.get_session_type_display()


class InterpreterSessionHistorySerializer(serializers.ModelSerializer):
    with_name = serializers.CharField(source="requester.full_name", read_only=True)
    scheduled_session_id = serializers.SerializerMethodField()

    session_type = serializers.CharField(
        source="get_specialisation_required_display", read_only=True
    )

    start = serializers.SerializerMethodField()
    ended_at = serializers.SerializerMethodField()
    duration_minutes = serializers.SerializerMethodField()

    # ADD THIS LINE HERE
    status = serializers.SerializerMethodField()

    class Meta:
        model = ServiceRequest
        fields = (
            "id",
            "scheduled_session_id",
            "with_name",
            "session_type",
            "start",
            "ended_at",
            "duration_minutes",
            "status",
        )
        read_only_fields = fields

    def get_start(self, obj):
        video = getattr(obj, "video_session", None)
        return (
            (video.connected_at if video else None) or obj.assigned_at or obj.created_at
        )

    def get_ended_at(self, obj):
        video = getattr(obj, "video_session", None)
        return (video.ended_at if video else None) or obj.ended_at

    def get_duration_minutes(self, obj):
        video = getattr(obj, "video_session", None)

        if not video or not video.connected_at:
            return 0

        ended_at = video.ended_at or obj.ended_at

        if not ended_at:
            return 0

        seconds = (ended_at - video.connected_at).total_seconds()

        return max(0, int(seconds // 60))

    def get_scheduled_session_id(self, obj):
        scheduled_session = getattr(obj, "scheduled_session", None)
        return scheduled_session.pk if scheduled_session else None

    def get_status(self, obj):
        mapping = {
            ServiceRequest.Status.ASSIGNED: "upcoming",
            ServiceRequest.Status.COMPLETED: "completed",
            ServiceRequest.Status.CANCELLED: "cancelled",
            ServiceRequest.Status.FAILED: "failed",
        }

        return mapping.get(obj.status, obj.status.lower())
