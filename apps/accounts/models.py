from datetime import timedelta

from django.conf import settings
from django.contrib.auth.base_user import AbstractBaseUser, BaseUserManager
from django.contrib.auth.models import PermissionsMixin
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone
from phonenumber_field.modelfields import PhoneNumberField


class UserManager(BaseUserManager):
    """Creates users identified by phone number (stored in E.164, e.g. +256772123456)."""

    use_in_migrations = True

    def _create_user(self, phone_number, password, **extra_fields):
        if not phone_number:
            raise ValueError("A phone number is required.")
        if extra_fields.get("role") not in self.model.Role.values:
            raise ValueError(
                f"A valid role is required, one of: {', '.join(self.model.Role.values)}."
            )
        email = extra_fields.pop("email", None)
        extra_fields["email"] = self.normalize_email(email).lower() if email else None
        user = self.model(phone_number=phone_number, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_user(self, phone_number, password=None, **extra_fields):
        extra_fields.setdefault("is_staff", False)
        extra_fields.setdefault("is_superuser", False)
        return self._create_user(phone_number, password, **extra_fields)

    def create_superuser(self, phone_number, password=None, **extra_fields):
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        extra_fields.setdefault("role", User.Role.ADMIN)
        if not extra_fields["is_staff"] or not extra_fields["is_superuser"]:
            raise ValueError(
                "A superuser must have is_staff=True and is_superuser=True."
            )
        return self._create_user(phone_number, password, **extra_fields)


class User(AbstractBaseUser, PermissionsMixin):
    """One account table for every role. Role-specific data lives in one-to-one profile
    models in each role's app (DeafUserProfile, InterpreterProfile, InstitutionProfile).

    Login: phone number OR email, plus password/PIN (see apps.accounts.backends).
    """

    class Role(models.TextChoices):
        DEAF_HOH = "deaf_hoh", "Deaf / Hard of Hearing"
        INTERPRETER = "interpreter", "Interpreter"
        INSTITUTION = "institution", "Institution"
        ADMIN = "admin", "Administrator"

    # Roles a new user can pick when they first open the platform. Admins are only created by staff.
    SELF_REGISTRATION_ROLES = (Role.DEAF_HOH, Role.INTERPRETER, Role.INSTITUTION)

    full_name = models.CharField(max_length=150)
    phone_number = PhoneNumberField(
        unique=True,
        help_text="Stored in international format, e.g. +256772123456. Local numbers default to Uganda.",
    )
    # Optional for most roles, required for interpreters (enforced in their registration serializer).
    # NULL (not "") when empty, so the unique constraint ignores users without an email.
    email = models.EmailField(unique=True, null=True, blank=True)
    role = models.CharField(max_length=20, choices=Role.choices)

    is_active = models.BooleanField(
        default=True,
        help_text="Untick to deactivate the account. Deactivated users cannot sign in.",
    )
    is_staff = models.BooleanField(
        default=False, help_text="Can log in to the Django admin site."
    )
    must_change_password = models.BooleanField(
        default=False,
        help_text="Set after an admin reset. The app should ask the user to choose a new password/PIN.",
    )
    date_joined = models.DateTimeField(default=timezone.now)
    terms_accepted_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the user accepted the Terms and Privacy Policy at sign-up. Empty if they never did.",
    )

    email_verified_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the user proved they own this email by entering the code we sent. Empty = not verified.",
    )

    objects = UserManager()

    USERNAME_FIELD = "phone_number"
    REQUIRED_FIELDS = ["full_name"]

    class Meta:
        ordering = ["-date_joined"]

    def __str__(self):
        return f"{self.full_name} ({self.phone_number})"

    @property
    def email_verified(self):
        return bool(self.email and self.email_verified_at)

    def save(self, *args, **kwargs):
        if self.email:
            self.email = self.email.strip().lower()
        else:
            self.email = None
        super().save(*args, **kwargs)


class RecoveryCode(models.Model):
    """A short-lived 6-digit code sent by email (V2-008 account recovery, and email verification).

    - email_verify: sent to the address a user registered with, to prove they own it.

    - self_recovery: sent to a user who forgot their password/PIN.
    - admin_reset: sent to an ADMIN to confirm they want to reset another user's password/PIN
      (for users without an email). `target_user` is the account being reset.

    Only a hash of the code is stored. A code is usable once, for 3 minutes, with 5 wrong tries.
    """

    # 3 minutes (10 until 2026-12-15): long enough to switch to the email app and type the code on a phone
    # (60 seconds was too short), short enough that an old code in an inbox is soon useless. Five wrong tries
    # still lock a code, so guessing one of a million codes stays hopeless.
    LIFETIME = timedelta(minutes=3)
    MAX_ATTEMPTS = 5

    class Purpose(models.TextChoices):
        SELF_RECOVERY = "self_recovery", "Self recovery"
        ADMIN_RESET = "admin_reset", "Admin-assisted reset"
        EMAIL_VERIFY = "email_verify", "Email verification"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="recovery_codes",
    )
    target_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="+",
    )
    purpose = models.CharField(max_length=20, choices=Purpose.choices)
    channel = models.CharField(max_length=10, default="email")
    code_hash = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)
    used_at = models.DateTimeField(null=True, blank=True)
    requested_ip = models.GenericIPAddressField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["user", "purpose", "used_at"])]

    def __str__(self):
        return f"{self.get_purpose_display()} code for {self.user} ({self.created_at:%Y-%m-%d %H:%M})"


class DayOfWeek(models.IntegerChoices):
    MONDAY = 0, "Monday"
    TUESDAY = 1, "Tuesday"
    WEDNESDAY = 2, "Wednesday"
    THURSDAY = 3, "Thursday"
    FRIDAY = 4, "Friday"
    SATURDAY = 5, "Saturday"
    SUNDAY = 6, "Sunday"


class BaseAvailability(models.Model):
    """Stores repeating weekly schedule rules linked to your User model."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="weekly_availabilities",
    )
    day_of_week = models.PositiveSmallIntegerField(choices=DayOfWeek.choices)
    start_time = models.TimeField()
    end_time = models.TimeField()

    class Meta:
        verbose_name_plural = "Base Availabilities"
        unique_together = ("user", "day_of_week", "start_time", "end_time")

    def clean(self):
        super().clean()

        if (
            self.start_time is not None
            and self.end_time is not None
            and self.start_time >= self.end_time
        ):
            raise ValidationError(
                {"end_time": "End time must be later than start time."}
            )

    def __str__(self):
        return f"{self.user} - {self.get_day_of_week_display()}"


class AvailabilityOverride(models.Model):
    """Handles specific dates like holidays, sick leave, or one-off shifts."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="availability_overrides",
    )
    specific_date = models.DateField()
    is_available = models.BooleanField(default=False)
    start_time = models.TimeField(blank=True, null=True)
    end_time = models.TimeField(blank=True, null=True)

    def clean(self):
        super().clean()

        if self.is_available:
            if self.start_time is None or self.end_time is None:
                raise ValidationError(
                    "Start and end times are required when available."
                )

            if self.start_time >= self.end_time:
                raise ValidationError(
                    {"end_time": "End time must be later than start time."}
                )

    def __str__(self):
        return f"{self.user} - Override {self.specific_date}"


class AvailabilityPeriod(models.Model):
    resource = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='routing_availability_periods'
    )
    start_time = models.DateTimeField(db_index=True)
    end_time = models.DateTimeField(db_index=True)
    is_active = models.BooleanField(default=True, db_index=True)

    class Meta:
        indexes = [
            models.Index(fields=['start_time', 'end_time', 'is_active']),
        ]

    def __str__(self):
        return f"{self.resource} available from {self.start_time} to {self.end_time}"
