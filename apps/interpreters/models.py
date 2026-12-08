from datetime import datetime, timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.validators import FileExtensionValidator, MaxValueValidator
from django.db import models
from django.utils import timezone

User = get_user_model()


class VerificationStatus(models.TextChoices):
    INACTIVE = "INACTIVE", "Inactive / Pending Review"
    APPROVED = "APPROVED", "Approved"
    REJECTED = "REJECTED", "Rejected"
    # Switched off by an admin after approval (V2-045), e.g. a lapsed certificate. Not routed to.
    DEACTIVATED = "DEACTIVATED", "Deactivated"


class Specialisation(models.TextChoices):
    GENERAL = "GENERAL", "General"
    MEDICAL = "MEDICAL", "Medical"
    LEGAL = "LEGAL", "Legal"
    OTHER = "OTHER", "Other"


def certification_upload_path(instance, filename):
    return f"certifications/user_{instance.interpreter.user_id}/{filename}"


class InterpreterProfile(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="interpreter_profile",
    )
    verification_status = models.CharField(
        max_length=20,
        choices=VerificationStatus.choices,
        default=VerificationStatus.INACTIVE,
        db_index=True,
    )
    is_available = models.BooleanField(default=False)
    specialisation = models.CharField(
        max_length=20,
        choices=Specialisation.choices,
        default=Specialisation.GENERAL,
    )
    specialisation_other = models.CharField(
        max_length=100,
        blank=True,
        default="",
        help_text="Custom specialisation text when 'OTHER' is selected.",
    )
    years_experience_value = models.PositiveIntegerField(null=True, blank=True)
    years_experience_set_at = models.DateTimeField(null=True, blank=True)
    specialisations = models.JSONField(
        default=list,
        blank=True,
        help_text="Everything the interpreter covers, from the specialisation library "
        "(see specialisations.py). `specialisation` is the one used for routing.",
    )
    sign_languages = models.JSONField(
        default=list,
        blank=True,
        help_text="List of sign language preferences, e.g. ['Ugandan Sign Language']",
    )
    working_hours_schedule = models.JSONField(
        default=dict,
        blank=True,
        help_text="General weekly schedule overview JSON.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                check=(
                    models.Q(is_available=False)
                    | models.Q(verification_status=VerificationStatus.APPROVED)
                ),
                name="available_only_if_approved",
            ),
        ]

    def all_specialisations(self):
        """Everything this interpreter covers. Profiles saved before the library existed fall back
        to their single specialisation."""
        return list(self.specialisations) or [self.specialisation]

    def has_specialisation(self, value):
        return value in self.all_specialisations()

    def specialisation_labels(self):
        from .specialisations import label_for

        return [
            label_for(v, self.specialisation_other) for v in self.all_specialisations()
        ]

    def clean(self):
        super().clean()
        if (
            self.verification_status == VerificationStatus.APPROVED
            and not self.user.email_verified
        ):
            raise ValidationError(
                {
                    "verification_status": "Cannot approve: this interpreter has not verified their email address."
                }
            )

    def __str__(self):
        return f"{self.user.full_name} ({self.get_verification_status_display()})"


class InterpreterAvailability(models.Model):
    interpreter = models.ForeignKey(
        InterpreterProfile,
        on_delete=models.CASCADE,
        related_name="availability_periods",
    )
    start_at = models.DateTimeField()
    end_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["start_at"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(end_at__gt=models.F("start_at")),
                name="availability_end_after_start",
            ),
        ]
        indexes = [
            models.Index(
                fields=["interpreter", "start_at", "end_at"],
                name="interp_avail_period_idx",
            ),
        ]

    def __str__(self):
        return f"{self.interpreter.user.full_name}: {self.start_at} - {self.end_at}"


class WeeklyAvailability(models.Model):
    """The default week: one row per weekday for each interpreter."""

    interpreter = models.ForeignKey(
        InterpreterProfile,
        on_delete=models.CASCADE,
        related_name="weekly_availability",
    )
    weekday = models.PositiveSmallIntegerField(
        validators=[MaxValueValidator(6)],  # 0 = Monday ... 6 = Sunday
    )
    is_available = models.BooleanField(default=False)
    start_time = models.TimeField(null=True, blank=True)
    end_time = models.TimeField(null=True, blank=True)

    class Meta:
        ordering = ["weekday"]
        constraints = [
            models.UniqueConstraint(
                fields=["interpreter", "weekday"],
                name="one_default_row_per_weekday",
            ),
        ]

    def __str__(self):
        return f"{self.interpreter.user.full_name} - weekday {self.weekday}"


class DateException(models.Model):
    """One specific date that differs from the default week."""

    interpreter = models.ForeignKey(
        InterpreterProfile,
        on_delete=models.CASCADE,
        related_name="date_exceptions",
    )
    date = models.DateField()
    is_available = models.BooleanField(default=False)
    start_time = models.TimeField(null=True, blank=True)
    end_time = models.TimeField(null=True, blank=True)

    class Meta:
        ordering = ["date"]
        constraints = [
            models.UniqueConstraint(
                fields=["interpreter", "date"],
                name="one_exception_per_date",
            ),
        ]

    def __str__(self):
        return f"{self.interpreter.user.full_name} - {self.date}"


class CertificationDocument(models.Model):
    interpreter = models.ForeignKey(
        InterpreterProfile,
        on_delete=models.CASCADE,
        related_name="certifications",
    )
    document = models.FileField(
        upload_to=certification_upload_path,
        validators=[FileExtensionValidator(["pdf", "jpg", "jpeg", "png"])],
    )
    document_name = models.CharField(max_length=255)
    certificate_type = models.CharField(max_length=100, blank=True, default="")
    issuing_organisation = models.CharField(max_length=255, blank=True, default="")
    uploaded_at = models.DateTimeField(auto_now_add=True)
    rejection_reason = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["-uploaded_at"]

    def __str__(self):
        return (
            f"Certification: {self.document_name} - {self.interpreter.user.full_name}"
        )


class VerificationDecision(models.Model):
    """One admin decision on an interpreter's verification: the V2-045 audit log.

    Rows are never edited or deleted. Both foreign keys use PROTECT so the history survives;
    deactivate a user instead of deleting them.
    """

    class Action(models.TextChoices):
        APPROVE = "approve", "Approved"
        REJECT = "reject", "Rejected"
        DEACTIVATE = "deactivate", "Deactivated"
        REACTIVATE = "reactivate", "Reactivated"

    interpreter = models.ForeignKey(
        InterpreterProfile,
        on_delete=models.PROTECT,
        related_name="decisions",
    )
    admin = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="+",
    )
    action = models.CharField(max_length=20, choices=Action.choices)
    reason = models.TextField(blank=True, default="")
    previous_status = models.CharField(
        max_length=20, choices=VerificationStatus.choices
    )
    new_status = models.CharField(max_length=20, choices=VerificationStatus.choices)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"{self.get_action_display()}: {self.interpreter.user.full_name} by {self.admin.full_name}"


class AvailabilityPeriod(models.Model):
    interpreter = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="availabilities"
    )
    start_time = models.DateTimeField()
    end_time = models.DateTimeField()

    class Meta:
        ordering = ["start_time"]
        constraints = [
            models.CheckConstraint(
                check=models.Q(end_time__gt=models.F("start_time")),
                name="check_end_time_after_start_time",
            )
        ]

    def __str__(self):
        return f"{self.interpreter.username}: {self.start_time} to {self.end_time}"

    def clean(self):
        # Prevent overlapping availability periods for the same interpreter
        overlapping = AvailabilityPeriod.objects.filter(
            interpreter=self.interpreter,
            start_time__lt=self.end_time,
            end_time__gt=self.start_time,
        )
        if self.pk:
            overlapping = overlapping.exclude(pk=self.pk)

        if overlapping.exists():
            raise ValidationError(
                "This period overlaps with an existing availability slot."
            )


class ScheduledSession(models.Model):
    class SessionType(models.TextChoices):
        MEDICAL = "medical", "Medical / Healthcare"
        LEGAL = "legal", "Legal / Court"
        EDUCATION = "education", "Education / School"
        SOCIAL = "social", "Social services/community"
        MEDIA = "media", "Media/broadcast"
        CONFERENCES = "conferences", "Conferences/events"
        RELIGIOUS = "religious", "Religious/church or mosque"
        POLICE = "police", "Police/security"
        OTHER = "other", "Other"

    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        CONFIRMED = "CONFIRMED", "Confirmed"
        CANCELLED = "CANCELLED", "Cancelled"

    # The Deaf user who is booking the session
    deaf_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="scheduled_sessions",
    )
    # Set when institution staff book, so the institution can see all of its bookings.
    institution = models.ForeignKey(
        "institutions.InstitutionProfile",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="scheduled_sessions",
    )

    # When is the session?
    date = models.DateField()
    time = models.TimeField()
    duration = models.PositiveIntegerField(
        help_text="Duration in minutes, e.g. 30, 45, 60"
    )

    # What kind of session?
    session_type = models.CharField(
        max_length=20,
        choices=SessionType.choices,
        default=SessionType.MEDICAL,
    )
    custom_session_type = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Custom text if session_type is 'other'",
    )

    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
    )
    # Who will interpret it. Set when an interpreter accepts (or an admin assigns one), and only then
    # is the booking CONFIRMED.
    interpreter = models.ForeignKey(
        InterpreterProfile,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="assigned_sessions",
    )
    confirmed_at = models.DateTimeField(null=True, blank=True)
    offered_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the booking was first offered to interpreters.",
    )
    # A long booking is split into blocks of at most BOOKING_BLOCK_MINUTES, one interpreter each. The
    # blocks share booking_group; a normal booking is block 1 of 1 with no group.
    booking_group = models.UUIDField(null=True, blank=True, db_index=True)
    block_number = models.PositiveSmallIntegerField(default=1)
    block_count = models.PositiveSmallIntegerField(default=1)
    # The live call opened for this booking, once someone starts it. Same call machinery as an
    # on-demand request, so the video room, chat and end-of-call all work unchanged.
    service_request = models.OneToOneField(
        "service_requests.ServiceRequest",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="scheduled_session",
    )

    class NoShow(models.TextChoices):
        INTERPRETER = "interpreter", "Interpreter did not join"
        BOOKER = "booker", "Person who booked did not join"
        BOTH = "both", "Nobody joined"

    # Filled in when nobody (or only one side) joined by ten minutes after the start.
    no_show = models.CharField(
        max_length=12, choices=NoShow.choices, blank=True, default=""
    )
    reminders_sent = models.JSONField(
        default=list,
        blank=True,
        help_text="Which reminders have gone out, e.g. ['day', 'soon']. Keeps each one to a single send.",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["date", "time"]

    def __str__(self):
        return f"{self.deaf_user.full_name} - {self.date} at {self.time} ({self.duration}m)"

    @property
    def starts_at(self):
        """When it begins, as a timezone-aware datetime in the server's local time (Africa/Kampala)."""
        return timezone.make_aware(datetime.combine(self.date, self.time))

    @property
    def ends_at(self):
        return self.starts_at + timedelta(minutes=self.duration)


class ScheduledSessionOffer(models.Model):
    """A booking offered to one interpreter, and what they did about it."""

    class Outcome(models.TextChoices):
        PENDING = "PENDING", "Waiting for an answer"
        ACCEPTED = "ACCEPTED", "Accepted"
        DECLINED = "DECLINED", "Declined"
        WITHDRAWN = "WITHDRAWN", "Closed (someone else took it, or it was cancelled)"

    session = models.ForeignKey(
        ScheduledSession, on_delete=models.CASCADE, related_name="offers"
    )
    interpreter = models.ForeignKey(
        InterpreterProfile,
        on_delete=models.CASCADE,
        related_name="scheduled_session_offers",
    )
    outcome = models.CharField(
        max_length=10, choices=Outcome.choices, default=Outcome.PENDING
    )
    offered_at = models.DateTimeField()
    responded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["offered_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["session", "interpreter"],
                name="one_offer_per_booking_and_interpreter",
            ),
        ]

    def __str__(self):
        return f"{self.interpreter_id} -> booking {self.session_id} ({self.outcome})"
