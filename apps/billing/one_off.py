"""Card G: one-off bookings from the landing page, for organisations without an account.

The organisation never signs in. Everything reaches them by email, and one link (/booking/<access_code>) shows
the booking and opens the video call:

1. request(): the organisation fills in the form; SignConnect's administrators are told.
2. accept(): an administrator accepts. The session is booked (in 2-hour blocks) and offered to interpreters
   straight away, and ONE email goes out: the confirmation, the invoice PDF (due before the session) and the
   booking link. Or decline() with a reason, which is emailed.
3. interpreter_confirmed(): each time an interpreter takes a block, the organisation is emailed their name.
4. invoice_paid(): when the payment is recorded (Record payment) the organisation gets a receipt saying the
   link is ready. Until then the call cannot open, for them or for the interpreter (call_may_open).
5. remind_day_before(): the day before, a reminder with the link (and a word about the invoice if unpaid).
6. The call: join() opens it from the link, 10 minutes before the start. The booked minutes are prepaid
   (charging.charge_session), so only minutes run past the booked length are charged.

Invoices and sessions must belong to an institution, so each organisation is a hidden institution record that
nobody can sign in to (no password, no email on the login, a made-up phone number), found again by its billing
email when the same organisation books again.
"""

import logging
import secrets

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


def _email(to, name, subject, body, *, button=None, highlight=None, icon="invoice", attachments=()):
    try:
        html = branded_html(body, highlight=highlight, icon=icon, button=button)
        send_branded_email(subject, body, html, to, name, log=logger, attachments=attachments)
    except Exception:  # email down, bad address: the booking carries on, it is logged
        logger.exception("one_off_email_failed to=%s subject=%s", to, subject)


def booking_link(booking):
    """The organisation's page for this booking (no sign-in: the code in the link is the key)."""
    return f"{settings.FRONTEND_URL.rstrip('/')}/booking/{booking.access_code}"


def _open_button(booking):
    return ("Open your booking", booking_link(booking))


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
        "SignConnect will review it. Once it is accepted we email you the confirmation, the invoice and a link to "
        "your booking. You do not need an account: the link opens the video call once the invoice is paid.\n",
        icon="booking",
    )
    return booking


def _hidden_phone():
    """A made-up number for the hidden login: 15 digits starting +2569, longer than any real Ugandan number, so
    it can never belong to a person (every login needs a unique phone number)."""
    User = get_user_model()
    while True:
        phone = "+2569" + "".join(secrets.choice("0123456789") for _ in range(10))
        if not User.objects.filter(phone_number=phone).exists():
            return phone


def _organisation(booking):
    """The organisation's hidden institution record: the one it booked with before (same billing email), or a
    new one. Nobody can sign in to it: no password, no email on the login."""
    from apps.institutions.models import (
        InstitutionProfile,
        InstitutionStaff,
        InstitutionStatus,
        OrganisationType,
        StaffRole,
    )

    earlier = (
        BillingDetails.objects.select_related("institution__user")
        .filter(
            billing_email__iexact=booking.email,
            institution__in=OneOffBooking.objects.filter(institution__isnull=False).values("institution"),
        )
        .first()
    )
    if earlier is not None:
        institution = earlier.institution
        institution.organisation_name = booking.organisation_name  # the name on the new invoice
        institution.save(update_fields=["organisation_name"])
        if booking.tin:
            earlier.tin = booking.tin
            earlier.save(update_fields=["tin"])
        return institution

    User = get_user_model()
    user = User.objects.create_user(  # no password given: it cannot be used to sign in
        _hidden_phone(), None, full_name=booking.organisation_name, role=User.Role.INSTITUTION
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
    return institution


def _book_sessions(booking):
    """Book the session in the organisation's record, in blocks of at most 2 hours (each its own interpreter)."""
    import uuid

    from apps.interpreters import scheduling
    from apps.interpreters.models import ScheduledSession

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
    return sessions


def _offer(sessions):
    from apps.interpreters import scheduling

    for session in sessions:
        scheduling.offer_session(session)


def accept(booking, admin, *, request=None, now=None):
    """Book the session, offer it to interpreters and send the one email: confirmation, invoice PDF and link.
    Raises OneOffError."""
    from .pdf import invoice_pdf

    now = now or timezone.now()
    with transaction.atomic():
        booking = OneOffBooking.objects.select_for_update().get(pk=booking.pk)
        if booking.status != Status.REQUESTED:
            raise OneOffError(f"This request is already {booking.get_status_display().lower()}.")
        institution = _organisation(booking)
        services.ensure_default_subscription(institution, now)
        invoice = services.issue_invoice(
            institution,
            [(f"Sign language interpreter, one-off booking: {describe(booking)}", booking.duration, booking.rate)],
            now=now,
            kind=Invoice.Kind.ONE_OFF,
        )
        # Due before the session, so it can be paid in time for the call to open.
        if invoice.due_date > booking.date:
            invoice.due_date = max(timezone.localdate(now), booking.date)
            invoice.save(update_fields=["due_date"])
        booking.status = Status.ACCEPTED
        booking.institution = institution
        booking.invoice = invoice
        booking.access_code = secrets.token_urlsafe(24)
        booking.reviewed_by = admin
        booking.reviewed_at = now
        booking.save()
        sessions = _book_sessions(booking)
        audit.record(
            AuditLog.Event.ONE_OFF_ACCEPTED,
            admin,
            request,
            target_user=institution.user,
            details={"booking": booking.pk, "invoice": invoice.number, "price": booking.price},
        )
    _offer(sessions)
    _email(
        booking.email,
        booking.contact_name,
        "Your interpreter session is booked",
        f"Hello {booking.contact_name},\n\nYour sign language interpreter session is booked: {describe(booking)}.\n\n"
        "Your booking link is below. Open it to see your booking and your interpreter, and on the day to join "
        "the video call (it opens 10 minutes before the start). You do not need an account. Anyone with the "
        f"link can join as {booking.organisation_name}, so share it only with the people taking part.\n\n"
        f"Invoice {invoice.number} (UGX {invoice.total:,}) is attached. Please pay it by "
        f"{invoice.due_date:%d %b %Y}, by bank transfer or Airtel Money, quoting the invoice number as the payment "
        "reference. The payment details are on the invoice. The video call opens once the payment is "
        "recorded.\n\n"
        "We are finding your interpreter now and will email you their name.\n",
        button=_open_button(booking),
        icon="booking",
        attachments=[(f"{invoice.number}.pdf", invoice_pdf(invoice), "application/pdf")],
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
    """The one-off booking's invoice is paid: the link can open the call. The organisation gets a receipt.
    (A booking accepted before 2026-12-15 has no sessions yet: they are booked and offered now.)"""
    booking = OneOffBooking.objects.filter(invoice=invoice).first()
    if booking is None:
        return None
    now = now or timezone.now()
    with transaction.atomic():
        booking = OneOffBooking.objects.select_for_update().get(pk=booking.pk)
        if booking.status != Status.ACCEPTED:
            return booking
        sessions = [] if booking.sessions.exists() else _book_sessions(booking)
        if not booking.access_code:
            booking.access_code = secrets.token_urlsafe(24)
        booking.status = Status.CONFIRMED
        booking.confirmed_at = now
        booking.save(update_fields=["status", "confirmed_at", "access_code"])
    _offer(sessions)
    transaction.on_commit(
        lambda: _email(
            booking.email,
            booking.contact_name,
            f"Payment received for {invoice.number}",
            f"Hello {booking.contact_name},\n\nThank you: we received your payment for invoice {invoice.number} "
            f"(UGX {invoice.total:,}). This email is your receipt.\n\n"
            f"Your session is ready: {describe(booking)}. On the day, open your booking link to join the video "
            "call. It opens 10 minutes before the start.\n",
            button=_open_button(booking),
            icon="booking",
        )
    )
    return booking


def for_session(session):
    """The one-off booking a booked session belongs to, or None."""
    return session.one_off_bookings.select_related("invoice").first()


def is_paid(booking):
    return booking.invoice is not None and booking.invoice.status == Invoice.Status.PAID


def call_may_open(session):
    """A one-off booking's call opens only once its invoice is paid. Every other booking: always."""
    booking = for_session(session)
    return booking is None or is_paid(booking)


def _block(session):
    """'Sun 20 Dec 2026 at 10:00, 2 hours' (with 'part 1 of 2' when the booking is split)."""
    text = f"{session.date:%a %d %b %Y} at {session.time:%H:%M}, {_length(session.duration)}"
    if session.block_count and session.block_count > 1:
        text += f" (part {session.block_number} of {session.block_count})"
    return text


def interpreter_confirmed(session):
    """An interpreter took (or was given) a block of a one-off booking: tell the organisation who it is."""
    booking = for_session(session)
    if booking is None or booking.status not in (Status.ACCEPTED, Status.CONFIRMED) or session.interpreter is None:
        return
    name = session.interpreter.user.full_name
    _email(
        booking.email,
        booking.contact_name,
        "Your interpreter is confirmed",
        f"Hello {booking.contact_name},\n\n{name} will interpret your session: {_block(session)}.\n\n"
        "Open your booking link on the day to join the video call. It opens 10 minutes before the start.\n",
        button=_open_button(booking),
        icon="session",
    )


def remind_day_before(session):
    """The day before (sent with the first block's reminder): the booking, the interpreter and the link."""
    booking = for_session(session)
    if booking is None or booking.status not in (Status.ACCEPTED, Status.CONFIRMED):
        return
    names = [s.interpreter.user.full_name for s in booking.sessions.select_related("interpreter__user")
             .order_by("date", "time") if s.interpreter_id]
    who = f"Your interpreter: {', '.join(dict.fromkeys(names))}.\n\n" if names else ""
    unpaid = ""
    if not is_paid(booking):
        unpaid = (
            f"Invoice {booking.invoice.number} (UGX {booking.invoice.total:,}) is not paid yet. The video call "
            "can only open once it is paid, so please pay today, quoting the invoice number. If you have already "
            "paid, please reply to this email so we can match your payment.\n\n"
        )
    _email(
        booking.email,
        booking.contact_name,
        "Reminder: your interpreter session is tomorrow",
        f"Hello {booking.contact_name},\n\nThis is a reminder of your session: {describe(booking)}.\n\n{who}"
        f"{unpaid}Open your booking link at the time to join the video call. It opens 10 minutes before the "
        "start.\n",
        button=_open_button(booking),
        icon="session",
    )


class LinkError(OneOffError):
    """Why the link cannot open the call right now. `code`: unpaid, no_interpreter, not_open, ended, closed."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _state(session, now):
    from apps.interpreters import scheduling
    from apps.interpreters.models import ScheduledSession

    call = session.service_request
    if session.status == ScheduledSession.Status.CANCELLED:
        return "cancelled"
    if (call is not None and call.ended_at is not None) or now > session.ends_at + scheduling.JOIN_LATE:
        return "finished"
    if session.interpreter_id is None:
        return "finding"
    if scheduling.join_window_open(session, now):
        return "open"
    return "confirmed"


def _sessions(booking):
    return list(
        booking.sessions.select_related("interpreter__user", "service_request").order_by("date", "time")
    )


def link_status(booking, now=None):
    """What the organisation's booking page shows."""
    from apps.interpreters import scheduling

    now = now or timezone.now()
    paid = is_paid(booking)
    blocks = []
    for session in _sessions(booking):
        state = _state(session, now)
        blocks.append(
            {
                "date": session.date,
                "time": session.time.strftime("%H:%M"),
                "duration": session.duration,
                "description": _block(session),
                "interpreter": session.interpreter.user.full_name if session.interpreter_id else "",
                "state": state,
                "opens_at": session.starts_at - scheduling.JOIN_EARLY,
            }
        )
    return {
        "organisation_name": booking.organisation_name,
        "contact_name": booking.contact_name,
        "description": describe(booking),
        "status": booking.status,
        "paid": paid,
        "invoice": {
            "number": booking.invoice.number,
            "total": booking.invoice.total,
            "due_date": booking.invoice.due_date,
        },
        "blocks": blocks,
        "can_join": paid and any(block["state"] == "open" for block in blocks),
    }


def join(booking, now=None):
    """Open (or join) the call of the block that is on now, as the organisation. Returns (call, user).
    Raises LinkError."""
    from apps.interpreters import scheduling

    now = now or timezone.now()
    if booking.status not in (Status.ACCEPTED, Status.CONFIRMED):
        raise LinkError("closed", "This booking is not active.")
    sessions = _sessions(booking)
    states = [(session, _state(session, now)) for session in sessions]
    if sessions and all(state in ("finished", "cancelled") for _, state in states):
        raise LinkError("ended", "This session has ended. Thank you for using SignConnect.")
    if not is_paid(booking):
        raise LinkError(
            "unpaid",
            f"Invoice {booking.invoice.number} is not paid yet. The video call opens once the payment is recorded.",
        )
    current = next((session for session, state in states if state == "open"), None)
    if current is None:
        waiting = next((session for session, state in states if state == "finding"), None)
        if waiting is not None and waiting.starts_at - scheduling.JOIN_EARLY <= now:
            raise LinkError("no_interpreter", "We are still finding your interpreter. Please try again shortly.")
        upcoming = next((session for session, state in states if state in ("confirmed", "finding")), None)
        opens = timezone.localtime(upcoming.starts_at - scheduling.JOIN_EARLY) if upcoming else None
        raise LinkError(
            "not_open",
            f"The call opens at {opens:%H:%M} on {opens:%a %d %b}." if opens else "There is no call to join now.",
        )
    user = booking.institution.user
    try:
        call = scheduling.start_call(current.pk, user, now=now)
    except scheduling.BookingNotAvailable as error:
        raise LinkError("not_open", str(error)) from None
    return call, user


def prepaid_minutes(service_request):
    """The minutes of a call already paid for by a one-off booking (0 if it is not one)."""
    session = getattr(service_request, "scheduled_session", None)
    if session is None or not session.one_off_bookings.exists():
        return 0
    return session.duration


def hidden_institution_ids():
    """The organisations' hidden records: left out of the admin Users and Institutions lists (they show under
    Billing, Bookings instead)."""
    return OneOffBooking.objects.filter(institution__isnull=False).values("institution")


def is_one_off_institution(institution):
    return OneOffBooking.objects.filter(institution=institution).exists()
