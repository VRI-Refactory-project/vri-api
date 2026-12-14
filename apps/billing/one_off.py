"""Card G: one-off bookings from the landing page, for organisations without an account. Paid first.

1. request(): the organisation fills in the form; SignConnect's administrators are told.
2. accept(): an administrator accepts. The organisation gets a simple institution account (on Starter, no
   free trial calls; a temporary password by email, like staff onboarding) and an invoice for the length
   booked at the Starter rate. Or decline() with a reason, which is emailed.
3. invoice_paid(): when the payment is recorded (Record payment), the session is booked in that account and
   offered to interpreters, as institution staff bookings are.
4. The call: the account signs in and joins like any institution. The booked minutes are prepaid
   (charging.charge_session), so only minutes run past the booked length are charged, on the monthly invoice.
"""

import logging
import secrets
import uuid

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from apps.audit import services as audit
from apps.audit.models import AuditLog
from apps.core.emailing import branded_html, send_branded_email
from apps.notifications.services import create_notification

from . import services
from .models import BillingDetails, Invoice, OneOffBooking

logger = logging.getLogger("apps.billing")
Status = OneOffBooking.Status

# The lengths that can be booked, in minutes (over 2 hours: 2-hour blocks, each with its own interpreter).
DURATIONS = (30, 60, 90, 120, 180, 240, 360, 480)


class OneOffError(Exception):
    """A request an administrator made that cannot be done (the message says why)."""


def rate():
    """The price per minute of a one-off booking: the Starter (default) plan's."""
    plan = services.default_plan()
    return plan.rate_per_minute if plan else 0


def _length(minutes):
    hours, rest = divmod(minutes, 60)
    parts = [f"{hours} hour{'s' if hours != 1 else ''}"] if hours else []
    if rest:
        parts.append(f"{rest} minutes")
    return " ".join(parts)


def describe(booking):
    """'Medical, Tue 15 Dec 2026 at 10:00, 1 hour'"""
    from apps.interpreters.models import ScheduledSession

    kind = dict(ScheduledSession.SessionType.choices).get(booking.session_type, booking.session_type)
    return f"{kind}, {booking.date:%a %d %b %Y} at {booking.time:%H:%M}, {_length(booking.duration)}"


def _email(to, name, subject, body, *, button=None, highlight=None, icon="invoice"):
    try:
        html = branded_html(body, highlight=highlight, icon=icon, button=button)
        send_branded_email(subject, body, html, to, name, log=logger)
    except Exception:  # email down, bad address: the booking carries on, it is logged
        logger.exception("one_off_email_failed to=%s subject=%s", to, subject)


def _admins():
    return get_user_model().objects.filter(role="admin", is_active=True)


def request(data):
    """Save a request from the landing page and tell SignConnect's administrators."""
    per_minute = rate()
    booking = OneOffBooking.objects.create(
        organisation_name=data["organisation_name"].strip(),
        tin=data.get("tin", "").strip(),
        contact_name=data["contact_name"].strip(),
        email=data["email"].strip().lower(),
        phone=data["phone"],
        date=data["date"],
        time=data["time"],
        duration=data["duration"],
        session_type=data["session_type"],
        note=data.get("note", "").strip(),
        rate=per_minute,
        price=data["duration"] * per_minute,
    )
    for admin in _admins():
        create_notification(
            user=admin,
            title="New one-off booking request",
            body=f"{booking.organisation_name} asks for an interpreter: {describe(booking)}. "
            f"UGX {booking.price:,}. Review it on Billing.",
            data={"screen": "billing", "one_off_booking": booking.pk},
        )
    _email(
        booking.email,
        booking.contact_name,
        "We received your interpreter booking request",
        f"Hello {booking.contact_name},\n\nThank you. We received your request for a sign language "
        f"interpreter: {describe(booking)}.\n\nThe price is UGX {booking.price:,} "
        f"({booking.duration:,} minutes at UGX {booking.rate:,} a minute).\n\n"
        "SignConnect will review it and email you an invoice. The session is booked once the invoice is paid.\n",
        icon="booking",
    )
    return booking


def _new_account(booking):
    """A simple institution account for the organisation, with a temporary password. Returns (user, password,
    institution)."""
    from apps.institutions.models import (
        InstitutionProfile,
        InstitutionStaff,
        InstitutionStatus,
        OrganisationType,
        StaffRole,
    )

    User = get_user_model()
    if User.objects.filter(email__iexact=booking.email).exists():
        raise OneOffError(
            f"An account already uses {booking.email}. Ask them to sign in and book from their account."
        )
    phone = f"+{booking.phone.lstrip('+')}"
    if User.objects.filter(phone_number=phone).exists():
        raise OneOffError(f"An account already uses the phone number {phone}. Ask them to sign in and book.")
    password = secrets.token_urlsafe(12)
    user = User.objects.create_user(
        phone,
        password,
        email=booking.email,
        full_name=booking.contact_name,
        role=User.Role.INSTITUTION,
        must_change_password=True,
        email_verified_at=timezone.now(),
    )
    institution = InstitutionProfile.objects.create(
        user=user,
        organisation_name=booking.organisation_name,
        organisation_type=OrganisationType.OTHER,
        organisation_type_other="One-off booking",
        status=InstitutionStatus.APPROVED,
    )
    InstitutionStaff.objects.create(institution=institution, user=user, role=StaffRole.ADMIN, created_by=user)
    BillingDetails.objects.create(institution=institution, billing_email=booking.email, tin=booking.tin)
    return user, password, institution


def accept(booking, admin, *, request=None, now=None):
    """Give the organisation an account and send the invoice. Raises OneOffError."""
    now = now or timezone.now()
    with transaction.atomic():
        booking = OneOffBooking.objects.select_for_update().get(pk=booking.pk)
        if booking.status != Status.REQUESTED:
            raise OneOffError(f"This request is already {booking.get_status_display().lower()}.")
        user, password, institution = _new_account(booking)
        services.ensure_default_subscription(institution, now)
        invoice = services.issue_invoice(
            institution,
            [(f"Sign language interpreter, one-off booking: {describe(booking)}", booking.duration, booking.rate)],
            now=now,
            kind=Invoice.Kind.ONE_OFF,
        )
        # Due before the session, so it can be booked in time.
        if invoice.due_date > booking.date:
            invoice.due_date = max(timezone.localdate(now), booking.date)
            invoice.save(update_fields=["due_date"])
        booking.status = Status.ACCEPTED
        booking.institution = institution
        booking.invoice = invoice
        booking.reviewed_by = admin
        booking.reviewed_at = now
        booking.save()
        audit.record(
            AuditLog.Event.ONE_OFF_ACCEPTED,
            admin,
            request,
            target_user=user,
            details={"booking": booking.pk, "invoice": invoice.number, "price": booking.price},
        )
    login_url = f"{settings.FRONTEND_URL.rstrip('/')}/sign-in"
    _email(
        booking.email,
        booking.contact_name,
        "Your SignConnect booking: account and invoice",
        f"Hello {booking.contact_name},\n\nWe have accepted your request for an interpreter: {describe(booking)}.\n\n"
        f"Please pay invoice {invoice.number} (UGX {invoice.total:,}) by {invoice.due_date:%d %b %Y}, by bank "
        "transfer or Airtel Money, quoting the invoice number as the payment reference. The payment details are "
        "on the invoice, which you can download from Billing once you sign in. The session is booked as soon as "
        "the payment is recorded.\n\n"
        f"We made you a SignConnect account for {booking.organisation_name}, to see the invoice and your "
        f"booking and to join the session. Sign in with your email ({booking.email}) and this temporary "
        f"password:\n\n    {password}\n\nYou will choose your own password when you first sign in.\n",
        button=("Sign in to SignConnect", login_url),
        highlight=password,
        icon="invite",
    )
    return booking


def decline(booking, reason, admin, *, request=None, now=None):
    """Turn the request down; the reason is emailed to the organisation."""
    reason = (reason or "").strip()
    if not reason:
        raise OneOffError("Say why, so the organisation knows.")
    with transaction.atomic():
        booking = OneOffBooking.objects.select_for_update().get(pk=booking.pk)
        if booking.status != Status.REQUESTED:
            raise OneOffError(f"This request is already {booking.get_status_display().lower()}.")
        booking.status = Status.DECLINED
        booking.decline_reason = reason[:300]
        booking.reviewed_by = admin
        booking.reviewed_at = now or timezone.now()
        booking.save()
        audit.record(
            AuditLog.Event.ONE_OFF_DECLINED,
            admin,
            request,
            details={"booking": booking.pk, "reason": booking.decline_reason},
        )
    _email(
        booking.email,
        booking.contact_name,
        "Your interpreter booking request",
        f"Hello {booking.contact_name},\n\nThank you for your request for an interpreter ({describe(booking)}). "
        f"We are sorry, we cannot take it:\n\n{booking.decline_reason}\n\n"
        "You are welcome to send a new request from the SignConnect website.\n",
        icon="booking",
    )
    return booking


def invoice_paid(invoice, *, now=None):
    """The one-off booking's invoice is paid: book the session in its account and offer it to interpreters."""
    from apps.interpreters import scheduling
    from apps.interpreters.models import ScheduledSession

    booking = OneOffBooking.objects.filter(invoice=invoice).first()
    if booking is None:
        return None
    now = now or timezone.now()
    with transaction.atomic():
        booking = OneOffBooking.objects.select_for_update().get(pk=booking.pk)
        if booking.status != Status.ACCEPTED:
            return booking
        blocks = scheduling.split_into_blocks(booking.date, booking.time, booking.duration)
        group = uuid.uuid4() if len(blocks) > 1 else None
        sessions = []
        for number, (day, at, minutes) in enumerate(blocks, start=1):
            extra = {"booking_group": group, "block_number": number, "block_count": len(blocks)} if group else {}
            sessions.append(
                ScheduledSession.objects.create(
                    deaf_user=booking.institution.user,
                    institution=booking.institution,
                    date=day,
                    time=at,
                    duration=minutes,
                    session_type=booking.session_type,
                    custom_session_type=booking.note[:100] if booking.session_type == "other" else "",
                    **extra,
                )
            )
        booking.sessions.set(sessions)
        booking.status = Status.CONFIRMED
        booking.confirmed_at = now
        booking.save(update_fields=["status", "confirmed_at"])
    for session in sessions:
        scheduling.offer_session(session)
    create_notification(
        user=booking.institution.user,
        title="Your session is booked",
        body=f"Payment received. {describe(booking)} is booked; we are finding your interpreter.",
        data={"screen": "booked-session", "session_id": sessions[0].pk},
    )
    _email(
        booking.email,
        booking.contact_name,
        "Your interpreter session is booked",
        f"Hello {booking.contact_name},\n\nThank you: we received your payment for invoice {invoice.number}. "
        f"Your session is booked: {describe(booking)}.\n\nWe are finding your interpreter now. Sign in to "
        "SignConnect at the time of the session and open it from Sessions to join the video call (it opens "
        "10 minutes before the start).\n",
        button=("Open SignConnect", f"{settings.FRONTEND_URL.rstrip('/')}/sign-in"),
        icon="booking",
    )
    return booking


def prepaid_minutes(service_request):
    """The minutes of a call already paid for by a one-off booking (0 if it is not one)."""
    session = getattr(service_request, "scheduled_session", None)
    if session is None or not session.one_off_bookings.exists():
        return 0
    return session.duration


def is_one_off_institution(institution):
    return OneOffBooking.objects.filter(institution=institution).exists()
