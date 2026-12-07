"""The one charging rule (batch 2): what a finished session counts for, and an institution's usage.

Whoever started the call pays:
- staff or an administrator of an institution (the request carries the institution): the session uses
  the institution's plan minutes. Nothing is charged per session; minutes over the plan are batch 3.
- a Deaf user, for themselves: priced by pricing.quote and collected from their mobile money number
  (collection.py). The interpreter is credited once the money is collected, or at once when there is
  nothing to collect (a free first session).

The interpreter earns ``INTERPRETER_RATE_PER_MINUTE`` for every minute of an institution session, paid
into their wallet once (the wallet entry's reference is unique per session, so ending a session twice or
a retry never pays twice).

Minutes are the duration the Sessions pages show (interpreter accepted -> call ended, nearest minute,
at least 1), capped at ``BILLING_MAX_SESSION_MINUTES`` like the Analytics page.
"""

import logging

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Count, Sum
from django.utils import timezone

from apps.service_requests.models import ServiceRequest
from apps.service_requests.serializers import session_duration_minutes

from . import collection, pricing
from .models import SessionCharge, Subscription
from .services import add_months, current_subscription

logger = logging.getLogger(__name__)
Status = Subscription.Status


def billable_minutes(service_request):
    minutes = session_duration_minutes(service_request)
    if minutes is None:
        return 0
    return min(minutes, settings.BILLING_MAX_SESSION_MINUTES)


def _pay_interpreter(charge, now):
    from apps.wallet.models import WalletEntry

    if charge.earning_entry_id:
        return

    entry = WalletEntry.objects.create(
        user=charge.interpreter,
        kind=WalletEntry.Kind.SESSION_EARNING,
        status=WalletEntry.Status.COMPLETED,
        amount=charge.interpreter_earning,
        reference=f"earning-{charge.service_request_id}",
        description=f"Session earning: {charge.minutes} min",
        service_request_id=charge.service_request_id,
        completed_at=now,
    )
    charge.earning_entry = entry
    charge.save(update_fields=["earning_entry"])


def charge_session(service_request, *, pay_interpreter=True, now=None):
    """Record what a finished session counted for, once. Returns the SessionCharge, or None if the session
    is not one this rule covers (not completed, or never started)."""
    now = now or timezone.now()
    if (
        service_request.status != ServiceRequest.Status.COMPLETED
        or service_request.assigned_at is None
    ):
        return None

    existing = SessionCharge.objects.filter(service_request=service_request).first()
    if existing:
        return existing
    if not service_request.institution_id:
        return _charge_deaf_user(service_request, now)

    minutes = billable_minutes(service_request)
    rate = settings.INTERPRETER_RATE_PER_MINUTE
    interpreter = (
        service_request.interpreter.user if service_request.interpreter_id else None
    )
    try:
        with transaction.atomic():
            charge = SessionCharge.objects.create(
                service_request=service_request,
                payer=SessionCharge.Payer.INSTITUTION,
                institution_id=service_request.institution_id,
                ended_at=service_request.ended_at or now,
                minutes=minutes,
                emergency=service_request.priority == ServiceRequest.Priority.EMERGENCY,
                interpreter=interpreter,
                interpreter_rate=rate,
                interpreter_earning=minutes * rate if interpreter else 0,
            )
            if pay_interpreter and interpreter and charge.interpreter_earning:
                _pay_interpreter(charge, now)
    except IntegrityError:
        # Recorded at the same moment by another process (a session ended twice): use that one.
        return SessionCharge.objects.filter(service_request=service_request).first()
    return charge


def subsidy_minutes_left(user, now):
    """What is left of the person's free subsidy minutes this calendar month."""
    month_start = timezone.localtime(now).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    )
    used = (
        SessionCharge.objects.filter(
            deaf_user=user, ended_at__gte=month_start
        ).aggregate(total=Sum("subsidised_minutes"))["total"]
        or 0
    )
    return max(0, settings.SUBSIDY_FREE_MINUTES_PER_MONTH - used)


def _charge_deaf_user(service_request, now):
    """Price a Deaf user's own session, record it once, then try to collect it."""
    user = service_request.requester
    interpreter = (
        service_request.interpreter.user if service_request.interpreter_id else None
    )
    minutes = billable_minutes(service_request)
    eligible = pricing.is_eligible(user)
    first = pricing.is_first_session(user, service_request)
    q = pricing.quote(
        minutes,
        first_session=first,
        emergency=service_request.priority == ServiceRequest.Priority.EMERGENCY,
        specialised=pricing.is_specialised(service_request.specialisation_required),
        eligible=eligible,
        subsidy_minutes_left=subsidy_minutes_left(user, now) if eligible else 0,
    )
    Status = SessionCharge.PaymentStatus
    try:
        with transaction.atomic():
            charge = SessionCharge.objects.create(
                service_request=service_request,
                payer=SessionCharge.Payer.DEAF_USER,
                deaf_user=user,
                ended_at=service_request.ended_at or now,
                minutes=minutes,
                emergency=service_request.priority == ServiceRequest.Priority.EMERGENCY,
                interpreter=interpreter,
                interpreter_rate=0,  # priced from the price list, not per minute
                interpreter_earning=q.interpreter_earning if interpreter else 0,
                first_session=first,
                eligible_for_subsidy=eligible,
                free_minutes=q.free_minutes,
                subsidised_minutes=q.subsidised_minutes,
                paid_minutes=q.paid_minutes,
                session_value=q.session_value,
                subsidy_cost=q.subsidy_cost,
                platform_fee=q.platform_fee,
                free_cost=q.free_cost,
                amount_due=q.amount_due,
                payment_status=Status.PENDING if q.amount_due else Status.NOT_REQUIRED,
            )
    except IntegrityError:
        return SessionCharge.objects.filter(service_request=service_request).first()
    if not q.amount_due:
        if interpreter and charge.interpreter_earning:
            _pay_interpreter(charge, now)
        return charge
    return collect(charge, now=now)


def collect(charge, *, now=None):
    """Try to take what a Deaf user owes. Safe to call again: a paid charge is left alone. On success the
    interpreter is credited. With no provider, no accepted number or a decline, the charge stays open
    (pending or failed) and can be tried again."""
    now = now or timezone.now()
    Status = SessionCharge.PaymentStatus
    if charge.payment_status not in (Status.PENDING, Status.FAILED):
        return charge
    provider = collection.get_provider()
    method = charge.deaf_user.payment_methods.filter(is_selected=True).first()
    if provider is None:
        return charge  # collecting is switched off: it simply waits
    if method is None or method.auto_charge_accepted_at is None:
        charge.payment_status = Status.FAILED
        charge.payment_message = "No payment number with automatic payment accepted"
        charge.save(update_fields=["payment_status", "payment_message"])
        return charge
    charge.payment_reference = (
        charge.payment_reference or f"session-{charge.service_request_id}"
    )
    result = provider.charge(
        phone=method.phone_number,
        network=method.network,
        amount=charge.amount_due,
        reference=f"{charge.payment_reference}-{timezone.now():%H%M%S%f}",
    )
    if not result.ok:
        charge.payment_status = Status.FAILED
        charge.payment_message = result.message[:200]
        charge.save(
            update_fields=["payment_status", "payment_message", "payment_reference"]
        )
        return charge
    with transaction.atomic():
        charge.payment_status = Status.PAID
        charge.payment_provider_ref = result.provider_ref
        charge.payment_message = ""
        charge.paid_at = now
        charge.save()
        if charge.interpreter_id and charge.interpreter_earning:
            _pay_interpreter(charge, now)
    return charge


def charge_session_safely(service_request):
    """For end_session: a failure here must never stop a session from ending. It is logged instead, and
    the backfill command can record the session later."""
    try:
        charge = charge_session(ServiceRequest.objects.get(pk=service_request.pk))
    except Exception:  # noqa: BLE001 (logged; the session has already ended)
        logger.exception(
            "Could not record the charge for session %s", service_request.pk
        )
        return
    if charge and charge.institution_id:
        from .limits import check_usage_alerts_safely  # batch 3: 80% and 100% alerts

        check_usage_alerts_safely(charge.institution)


# --- usage ---


def usage_window(subscription, now=None):
    """The stretch of time whose minutes count against the allowance now, and that allowance.

    During the trial: the trial, with the trial minutes. After it: the current month of the billing
    period (an annual plan's minutes are per month too), with the plan's minutes per month.
    """
    now = now or timezone.now()
    if subscription.status == Status.TRIAL:
        return (
            subscription.current_period_start,
            subscription.trial_ends_at or subscription.current_period_end,
            settings.BILLING_TRIAL_MINUTES,
        )
    start, period_end = (
        subscription.current_period_start,
        subscription.current_period_end,
    )
    months = 1
    while add_months(subscription.current_period_start, months) <= min(now, period_end):
        start = add_months(subscription.current_period_start, months)
        months += 1
    end = min(add_months(start, 1), period_end)
    if (
        end <= start
    ):  # the period has just ended and the sweep has not rolled it over yet
        end = period_end
    return start, end, subscription.minutes_per_month


def minutes_used(institution, start, end):
    return (
        SessionCharge.objects.filter(
            institution=institution, ended_at__gte=start, ended_at__lt=end
        ).aggregate(total=Sum("minutes"))["total"]
        or 0
    )


def usage(institution, now=None, *, recent=50):
    """The institution administrator's usage: this window's minutes against the allowance, minutes by
    staff member, and the window's sessions. None when the institution has no open subscription."""
    now = now or timezone.now()
    subscription = current_subscription(institution)
    if subscription is None:
        return None
    from .limits import (
        access_problem,
        allowance as allowance_now,
    )  # limits builds on this module

    minutes = allowance_now(subscription, now)
    start, end = minutes["window_start"], minutes["window_end"]
    allowance, used = minutes["total"], minutes["used"]
    charges = SessionCharge.objects.filter(
        institution=institution, ended_at__gte=start, ended_at__lt=end
    )
    problem = access_problem(institution, now)

    by_staff = (
        charges.values(
            "service_request__requester_id",
            "service_request__requester__full_name",
            "service_request__requester__institution_staff__job_title",
        )
        .annotate(minutes=Sum("minutes"), sessions=Count("id"))
        .order_by("-minutes", "service_request__requester__full_name")
    )
    sessions = charges.select_related("service_request__requester").order_by(
        "-ended_at", "-id"
    )[:recent]
    return {
        "trial": subscription.status == Status.TRIAL,
        "window_start": start,
        "window_end": end,
        # Calendar days in Kampala time: on 2 Dec a month ending 1 Jan has 30 days left.
        "days_left": max(0, (timezone.localdate(end) - timezone.localdate(now)).days),
        "allowance": allowance,
        "plan_minutes": minutes["plan_minutes"],
        "topup_minutes": minutes["topup_minutes"],
        "used": used,
        # Batch 3: whether non-emergency sessions are limited now, and why (emergencies never are).
        "limited": {"code": problem.code, "message": problem.message}
        if problem
        else None,
        "remaining": max(0, allowance - used),
        "percent": min(100, round(used * 100 / allowance)) if allowance else 0,
        "over": max(0, used - allowance),
        "by_staff": [
            {
                "staff_id": row["service_request__requester_id"],
                "name": row["service_request__requester__full_name"]
                or "Former staff member",
                "department": row[
                    "service_request__requester__institution_staff__job_title"
                ]
                or "",
                "minutes": row["minutes"],
                "sessions": row["sessions"],
            }
            for row in by_staff
        ],
        "sessions": [
            {
                "id": charge.service_request_id,
                "ended_at": charge.ended_at,
                "staff": charge.service_request.requester.full_name,
                "minutes": charge.minutes,
                "emergency": charge.emergency,
            }
            for charge in sessions
        ],
    }


def usage_line(subscription, now=None):
    """An information line for a renewal invoice: the minutes used so far in the current window."""
    now = now or timezone.now()
    start, end, allowance = usage_window(subscription, now)
    used = minutes_used(subscription.institution, start, end)
    day = timezone.localtime(now).strftime("%d %b %Y").lstrip("0")
    return f"Minutes used this month (to {day}): {used:,} of {allowance:,}. For information, not charged."
