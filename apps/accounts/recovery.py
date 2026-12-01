"""Account recovery (V2-008): email codes, admin-assisted resets and signing users out everywhere.

Views stay thin; all the rules live here so they are easy to test and to extend (e.g. SMS later).
"""

import logging
import secrets
from datetime import timedelta

from django.contrib.auth.hashers import check_password, make_password
from django.db import transaction
from django.db.models import F, Sum
from django.utils import timezone
from rest_framework_simplejwt.token_blacklist.models import (
    BlacklistedToken,
    OutstandingToken,
)

from apps.core.emailing import code_email_html, send_branded_email

from .models import RecoveryCode

logger = logging.getLogger("apps.accounts.recovery")

RESEND_COOLDOWN_SECONDS = 60
MAX_CODES_PER_HOUR = 5
MAX_CODES_PER_DAY = 10
MAX_FAILED_ATTEMPTS_PER_DAY = (
    15  # across all codes; after this, recovery is locked for 24 hours
)
# Used to spend the same hashing time when there is no code to check (unknown account).
_DUMMY_HASH = make_password("000000")


def _generate_code():
    return f"{secrets.randbelow(1_000_000):06d}"


def is_locked(user, purpose):
    """Too many wrong codes for this account in the last 24 hours."""
    since = timezone.now() - timedelta(days=1)
    failed = (
        RecoveryCode.objects.filter(
            user=user, purpose=purpose, created_at__gte=since
        ).aggregate(total=Sum("attempts"))["total"]
        or 0
    )
    return failed >= MAX_FAILED_ATTEMPTS_PER_DAY


def issue_code(user, purpose, target_user=None, ip=None):
    """Create a new code for `user` (older ones stop working) and email it.

    Returns "sent", or why nothing was sent: "cooldown", "limited", "locked" or "failed".
    """
    now = timezone.now()
    history = RecoveryCode.objects.filter(user=user, purpose=purpose)
    if history.filter(
        target_user=target_user,
        used_at__isnull=True,
        created_at__gte=now - timedelta(seconds=RESEND_COOLDOWN_SECONDS),
    ).exists():
        reason = "cooldown"
    elif (
        history.filter(created_at__gte=now - timedelta(hours=1)).count()
        >= MAX_CODES_PER_HOUR
        or history.filter(created_at__gte=now - timedelta(days=1)).count()
        >= MAX_CODES_PER_DAY
    ):
        reason = "limited"
    elif is_locked(user, purpose):
        reason = "locked"
    else:
        reason = None
    if reason:
        logger.warning(
            "recovery_code_not_sent reason=%s user=%s purpose=%s ip=%s",
            reason,
            user.pk,
            purpose,
            ip,
        )
        return reason

    code = _generate_code()
    with transaction.atomic():
        # Older codes stop working but are kept, so the hourly/daily limits can count them.
        history.filter(
            target_user=target_user, used_at__isnull=True, expires_at__gt=now
        ).update(expires_at=now)
        rc = RecoveryCode.objects.create(
            user=user,
            target_user=target_user,
            purpose=purpose,
            code_hash=make_password(code),
            expires_at=now + RecoveryCode.LIFETIME,
            requested_ip=ip,
        )
    try:
        _send_code_email(user, code, purpose, target_user)
    except Exception:
        rc.delete()
        logger.exception("recovery_email_failed user=%s purpose=%s", user.pk, purpose)
        return "failed"
    logger.info(
        "recovery_code_sent user=%s purpose=%s target=%s ip=%s",
        user.pk,
        purpose,
        getattr(target_user, "pk", None),
        ip,
    )
    return "sent"


def check_code(user, code, purpose, target_user=None):
    """Return the matching usable RecoveryCode, or None. A wrong guess counts as an attempt."""
    if user is None or is_locked(user, purpose):
        check_password(code, _DUMMY_HASH)
        return None
    rc = (
        RecoveryCode.objects.filter(
            user=user, purpose=purpose, target_user=target_user, used_at__isnull=True
        )
        .order_by("-created_at")
        .first()
    )
    if (
        rc is None
        or rc.expires_at <= timezone.now()
        or rc.attempts >= RecoveryCode.MAX_ATTEMPTS
    ):
        check_password(code, _DUMMY_HASH)
        return None
    if not check_password(code, rc.code_hash):
        RecoveryCode.objects.filter(pk=rc.pk).update(attempts=F("attempts") + 1)
        logger.info("recovery_code_wrong user=%s purpose=%s", user.pk, purpose)
        return None
    return rc


def mark_used(recovery_code):
    """Atomically claim the code. Returns False if another request used it first."""
    return (
        RecoveryCode.objects.filter(pk=recovery_code.pk, used_at__isnull=True).update(
            used_at=timezone.now()
        )
        == 1
    )


def sign_out_everywhere(user):
    """Blacklist every refresh token the user holds, so other devices must sign in again.

    Access tokens already issued keep working until they expire (30 minutes).
    """
    for token in OutstandingToken.objects.filter(user=user):
        BlacklistedToken.objects.get_or_create(token=token)


def set_new_password(user, new_password, *, must_change=False):
    """Change only the password (and the must-change flag). Role, profile and status are untouched."""
    user.set_password(new_password)
    user.must_change_password = must_change
    user.save(update_fields=["password", "must_change_password"])
    RecoveryCode.objects.filter(
        user=user,
        purpose=RecoveryCode.Purpose.SELF_RECOVERY,
        used_at__isnull=True,
        expires_at__gt=timezone.now(),
    ).update(expires_at=timezone.now())
    sign_out_everywhere(user)


def mark_email_verified(user):
    """Record that the user proved they own their email."""
    user.email_verified_at = timezone.now()
    user.save(update_fields=["email_verified_at"])


def mask_email(email):
    name, _, domain = email.partition("@")
    return f"{name[:2]}{'*' * max(len(name) - 2, 1)}@{domain}"


def first_name(user):
    """"Amina" for "Amina Okafor"; "there" when there is no name, so "Hi there,"."""
    parts = (getattr(user, "full_name", "") or "").split()
    return parts[0] if parts else "there"


def expiry_text(seconds):
    """"This code expires in 10 minutes and works once." (or seconds, for a lifetime under a minute)."""
    if seconds >= 60 and seconds % 60 == 0:
        minutes = seconds // 60
        span = f"{minutes} minute{'' if minutes == 1 else 's'}"
    else:
        span = f"{seconds} seconds"
    return f"This code expires in {span} and works once."


def _code_email_parts(user, code, purpose, target_user, seconds):
    """The subject, plain-text body and HTML body for a one-time-code email.

    Short, plain sentences: many people who use SignConnect read English as a second language,
    after sign language.
    """
    expires = expiry_text(seconds)
    if purpose == RecoveryCode.Purpose.EMAIL_VERIFY:
        subject = "Verify your SignConnect email"
        heading = "Confirm your email"
        icon = "verify"
        intro = (
            "Welcome to SignConnect! One quick step: confirm that this email address is yours. "
            "We use it for booking reminders and to keep your account safe."
        )
        safety = "Never share this code with anyone. Did not sign up? You can ignore this email."
    elif purpose == RecoveryCode.Purpose.SELF_RECOVERY:
        subject = "Your SignConnect recovery code"
        heading = "Let's get you back in"
        icon = "recover"
        intro = "You asked to get back into your SignConnect account. Use this code to continue."
        safety = (
            "Never share this code with anyone, including SignConnect staff. Did not ask for it? "
            "Ignore this email: your account has not changed."
        )
    else:
        subject = "Confirm a SignConnect password reset"
        heading = "Confirm a password reset"
        icon = "confirm"
        intro = (
            f"You asked to reset the password/PIN for {target_user.full_name} "
            f"({target_user.phone_number}). Enter this code to confirm."
        )
        safety = "Did not request this? Tell the tech lead immediately."
    greeting = f"Hi {first_name(user)},"
    text = f"{greeting}\n\n{intro}\n\nYour code: {code}\n\n{expires}\n\n{safety}\n"
    html = code_email_html(
        heading=heading,
        greeting=greeting,
        intro=intro,
        code=code,
        expires_text=expires,
        safety_note=safety,
        preheader=f"Your SignConnect code is {code}. {expires}",
        icon=icon,
    )
    return subject, text, html


def _send_code_email(user, code, purpose, target_user=None):
    seconds = int(RecoveryCode.LIFETIME.total_seconds())
    subject, text, html = _code_email_parts(user, code, purpose, target_user, seconds)
    send_branded_email(subject, text, html, user.email, user.full_name, log=logger)
