"""What an institution may do now, and the reminders on the way (pricing v2).

- Running out of included minutes never stops calls: extra minutes are charged at the plan's price per
  minute (the client's package pricing).
- An invoice more than BILLING_OVERDUE_GRACE_DAYS past its due date PAUSES normal calls (started now or
  booked ahead) until it is paid. Only BILLING_EMERGENCY_CALLS_WHILE_BLOCKED emergency calls can be made
  until then (the client's concern: emergency calls must not be a way round paying). Each is still
  charged, and SignConnect's administrators are told.
- Without a plan (normally none: every approved institution is put on the default plan) calls are
  paused only once BILLING_REQUIRE_PLAN is on.
- Bookings made earlier are honoured: joining a booked session is never refused.
- Reminders, once each per month: BILLING_LOW_MINUTES_WARNING included minutes left, and
  BILLING_RENEWAL_REMINDER_DAYS before the plan renews. Administrators get the minutes left and the
  renewal in one message (dashboard alert, notification, email); staff a short notice with no prices.
"""

import logging
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.notifications.services import create_notification
from apps.service_requests.models import ServiceRequest

from .models import BillingAlert, Invoice, Subscription
from .services import (
    OPEN,
    _day,
    _tell_institution,
    _tell_staff,
    current_subscription,
    start_of_day,
    ugx,
    units_between,
)

logger = logging.getLogger("apps.billing")
Status = Subscription.Status


class BillingBlocked(Exception):
    """A call is not allowed now. `code` is for the app; the message is for the person."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


# --- may a call start? ---------------------------------------------------------------------------


def long_overdue_invoices(institution, now=None):
    today = timezone.localdate(now or timezone.now())
    return Invoice.objects.filter(
        institution=institution,
        status=Invoice.Status.OVERDUE,
        due_date__lt=today - timedelta(days=settings.BILLING_OVERDUE_GRACE_DAYS),
    )


def _paused_since(institution, now):
    """When calls were paused: the day after the grace days of the oldest long-overdue invoice."""
    oldest = long_overdue_invoices(institution, now).order_by("due_date").first()
    if oldest is None:
        return start_of_day(timezone.localdate(now))
    return start_of_day(
        oldest.due_date + timedelta(days=settings.BILLING_OVERDUE_GRACE_DAYS + 1)
    )


def _calls_paused(left):
    allowed = settings.BILLING_EMERGENCY_CALLS_WHILE_BLOCKED
    if left:
        more = f"Only {left} emergency call{'s' if left != 1 else ''} can be made until then."
    else:
        more = f"The {allowed} emergency calls allowed until then have been used."
    return BillingBlocked(
        "invoice_overdue",
        f"Calls are paused until your institution's subscription is paid. {more}",
    )


def access_problem(institution, now=None):
    """Why normal calls are paused now (a BillingBlocked), or None when they are not."""
    now = now or timezone.now()
    if institution is None:
        return None
    subscription = current_subscription(institution)
    if subscription is None and settings.BILLING_REQUIRE_PLAN:
        return BillingBlocked(
            "no_plan",
            "Your institution does not have a SignConnect plan yet, so calls are paused. "
            f"Only {settings.BILLING_EMERGENCY_CALLS_WHILE_BLOCKED} emergency calls can be made until then.",
        )
    if long_overdue_invoices(institution, now).exists():
        return _calls_paused(emergency_calls_left(institution, now, paused=True))
    return None


def emergency_calls_left(institution, now=None, *, paused=None):
    """How many emergency calls the institution can still make while its calls are paused (None if they
    are not paused)."""
    now = now or timezone.now()
    if paused is None:
        paused = access_problem(institution, now) is not None
    if not paused:
        return None
    used = ServiceRequest.objects.filter(
        institution=institution,
        priority=ServiceRequest.Priority.EMERGENCY,
        created_at__gte=_paused_since(institution, now),
    ).count()
    return max(0, settings.BILLING_EMERGENCY_CALLS_WHILE_BLOCKED - used)


def ensure_may_start(institution, *, emergency, now=None):
    """Raise BillingBlocked when billing does not allow this call now. Never for people outside an
    institution; an emergency only once the emergency calls allowed while paused are used up."""
    if institution is None:
        return
    now = now or timezone.now()
    problem = access_problem(institution, now)
    if problem is None:
        return
    if emergency and emergency_calls_left(institution, now, paused=True):
        return
    if emergency:
        raise BillingBlocked(
            "emergency_calls_used",
            "Calls are paused until your institution's subscription is paid, and the "
            f"{settings.BILLING_EMERGENCY_CALLS_WHILE_BLOCKED} emergency calls allowed until then have been used.",
        )
    raise problem


def emergency_started(service_request):
    """An emergency call made while calls are paused: tell the institution and SignConnect's admins."""
    from apps.institutions.models import InstitutionAlert

    institution = service_request.institution
    if institution is None or access_problem(institution) is None:
        return
    left = emergency_calls_left(institution, paused=True)
    allowed = settings.BILLING_EMERGENCY_CALLS_WHILE_BLOCKED
    message = (
        f"An emergency call was made while calls are paused for an unpaid invoice "
        f"({allowed - left} of {allowed} allowed)."
    )
    InstitutionAlert.objects.create(
        institution=institution,
        title="Emergency call while calls are paused",
        message=message,
        severity=InstitutionAlert.Severity.URGENT,
    )
    for admin in get_user_model().objects.filter(role="admin", is_active=True):
        create_notification(
            user=admin,
            title=f"{institution.organisation_name}: emergency call while an invoice is overdue",
            body=f"{institution.organisation_name} made an emergency call while its calls are paused for an "
            f"unpaid invoice ({allowed - left} of {allowed} allowed).",
            data={"screen": "billing"},
        )


def emergency_started_safely(service_request):
    try:
        emergency_started(service_request)
    except Exception:  # noqa: BLE001 (logged; must never get in the way of an emergency call)
        logger.exception(
            "billing_emergency_alert_failed request=%s", service_request.pk
        )


def ensure_wallet_covers_a_call(user, *, emergency, minutes=None):
    """A Deaf user's call needs money in the wallet: at least ``WALLET_MIN_START_MINUTES`` (15) minutes at the
    Starter price, or for a booked call the minutes they picked (never fewer than 15). A free trial call needs
    nothing, and an emergency is never refused."""
    from apps.wallet import services as wallet

    from . import deaf_pricing

    if emergency or deaf_pricing.trial_calls_left(user) > 0:
        return
    wanted = max(settings.WALLET_MIN_START_MINUTES, minutes or 0)
    needed = wanted * deaf_pricing.rate_per_minute()
    if wallet.balance(user)["available"] < needed:
        raise BillingBlocked(
            "wallet_too_low",
            f"You need at least UGX {needed:,} in your wallet ({wanted} minutes) to start a call. "
            "Please add money on My Payments.",
        )


# --- reminders -------------------------------------------------------------------------------------


def _once(institution, kind, key):
    """True the first time (institution, kind, key) is seen, False afterwards."""
    try:
        with transaction.atomic():
            BillingAlert.objects.create(institution=institution, kind=kind, key=key)
    except IntegrityError:
        return False
    return True


def _minutes_and_renewal(subscription, now):
    """One message: the included minutes left this month and when (and for what) the plan renews."""
    used = units_between(
        subscription.institution,
        subscription.current_period_start,
        subscription.current_period_end,
    )
    left = max(0, subscription.minutes_per_month - used)
    plan = subscription.next_plan or subscription.plan
    fee = plan.monthly_price if subscription.next_plan_id else subscription.price
    renewal = (
        f"Your {plan.name} plan renews on {_day(subscription.current_period_end)}"
        + (f" ({ugx(fee)} a month)." if fee else ".")
    )
    if subscription.minutes_per_month:
        minutes = (
            f"Only {left:,} of your {subscription.minutes_per_month:,} minutes are left this month. "
            f"Please renew your minutes to keep the service running: after they are used, calls are charged "
            f"at {ugx(subscription.rate_per_minute)} per minute until then."
        )
    else:
        minutes = (
            f"Calls are charged at {ugx(subscription.rate_per_minute)} per minute."
        )
    return left, f"{minutes} {renewal}"


STAFF_LOW_MINUTES = (
    "Your institution's minutes for this month are running low. Calls can continue, but extra minutes are "
    "charged until the subscription renews."
)


def _remind(subscription, kind, subject, now):
    from apps.institutions.models import InstitutionAlert

    institution = subscription.institution
    if not _once(institution, kind, subscription.current_period_start.isoformat()[:19]):
        return False
    left, text = _minutes_and_renewal(subscription, now)
    InstitutionAlert.objects.create(
        institution=institution,
        title=subject,
        message=text,
        severity=InstitutionAlert.Severity.WARNING,
    )
    transaction.on_commit(
        lambda: _tell_institution(institution, subject, f"Hello,\n\n{text}\n")
    )
    if kind == BillingAlert.Kind.LOW_MINUTES:
        _tell_staff(institution, "Minutes running low", STAFF_LOW_MINUTES)
    return True


def check_low_minutes(institution, now=None):
    """After a session: tell the institution once a month when only a few included minutes are left."""
    now = now or timezone.now()
    subscription = current_subscription(institution)
    if subscription is None or not subscription.minutes_per_month:
        return False
    used = units_between(
        institution, subscription.current_period_start, subscription.current_period_end
    )
    if subscription.minutes_per_month - used > settings.BILLING_LOW_MINUTES_WARNING:
        return False
    left = max(0, subscription.minutes_per_month - used)
    return _remind(
        subscription,
        BillingAlert.Kind.LOW_MINUTES,
        f"Only {left:,} minutes left this month",
        now,
    )


def check_low_minutes_safely(institution):
    try:
        check_low_minutes(institution)
    except Exception:  # noqa: BLE001 (logged; reminders must never get in the way of a session)
        logger.exception(
            "billing_low_minutes_failed institution=%s",
            getattr(institution, "pk", None),
        )


def renewal_reminders(now=None):
    """The sweep: a week before a plan with a monthly fee renews, tell the institution once."""
    now = now or timezone.now()
    soon = Subscription.objects.filter(
        status__in=OPEN,
        current_period_end__gt=now,
        current_period_end__lte=now
        + timedelta(days=settings.BILLING_RENEWAL_REMINDER_DAYS),
    ).select_related("plan", "next_plan", "institution")
    told = 0
    for subscription in soon:
        fee = (
            subscription.next_plan.monthly_price
            if subscription.next_plan_id
            else subscription.price
        )
        if not fee:
            continue  # nothing to renew: the default plan has no fee
        if _remind(
            subscription,
            BillingAlert.Kind.RENEWAL_REMINDER,
            f"Your {(subscription.next_plan or subscription.plan).name} plan renews on "
            f"{_day(subscription.current_period_end)}",
            now,
        ):
            told += 1
    return told


def alert_long_overdue(now=None):
    """The sweep: tell each institution once per invoice that normal calls are now paused."""
    from apps.institutions.models import InstitutionAlert

    today = timezone.localdate(now or timezone.now())
    allowed = settings.BILLING_EMERGENCY_CALLS_WHILE_BLOCKED
    told = 0
    for invoice in Invoice.objects.filter(
        status=Invoice.Status.OVERDUE,
        due_date__lt=today - timedelta(days=settings.BILLING_OVERDUE_GRACE_DAYS),
    ).exclude(kind=Invoice.Kind.ONE_OFF).select_related("institution"):  # nothing to pause: no sign-in
        institution = invoice.institution
        if not _once(institution, BillingAlert.Kind.OVERDUE_LIMIT, invoice.number):
            continue
        InstitutionAlert.objects.create(
            institution=institution,
            title="Calls paused until an invoice is paid",
            message=f"Invoice {invoice.number} ({ugx(invoice.total)}) is more than "
            f"{settings.BILLING_OVERDUE_GRACE_DAYS} days overdue. Until it is paid, normal calls are paused and "
            f"only {allowed} emergency calls can be made.",
            severity=InstitutionAlert.Severity.URGENT,
        )
        body = (
            f"Hello,\n\nInvoice {invoice.number} ({ugx(invoice.total)}) was due on {invoice.due_date:%d %b %Y} "
            f"and is now more than {settings.BILLING_OVERDUE_GRACE_DAYS} days overdue.\n\n"
            f"Until it is paid, your staff cannot make normal calls, and only {allowed} emergency calls can be "
            "made. Please pay by bank transfer, quoting the invoice number. If you have already paid, please "
            "contact SignConnect so we can match your payment.\n"
        )
        transaction.on_commit(
            lambda inst=institution, b=body, n=invoice.number: _tell_institution(
                inst, f"Invoice {n}: calls paused until it is paid", b
            )
        )
        _tell_staff(
            institution,
            "Calls paused",
            f"Calls are paused until your institution's subscription is paid. Only {allowed} emergency calls "
            "can be made until then.",
        )
        told += 1
    return told
