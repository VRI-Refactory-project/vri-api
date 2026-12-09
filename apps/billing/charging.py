"""The one charging rule: what a finished session counts for, and an institution's usage (pricing v2).

Whoever started the call pays:
- staff or an administrator of an institution (the request carries the institution, including sessions
  they booked): the session counts against the institution's plan. The Deaf client with them never pays.
- a Deaf user, for themselves from their own dashboard: every minute (rounded up) at the Starter price after
  their free trial calls (deaf_pricing.price), taken from their in-app wallet when the call ends. A call is
  ended when the wallet can no longer pay for the next minute (end_calls_out_of_money). The interpreter is
  always credited in full; if the wallet came up short the platform covers the rest.

For an institution session:
- minutes: the duration the Sessions pages show (interpreter accepted -> call ended, nearest minute,
  at least 1), never more than BILLING_MAX_SESSION_MINUTES (a call left running);
- one of the institution's first BILLING_TRIAL_CALLS sessions is a free trial call: its first
  BILLING_TRIAL_CALL_MINUTES cost nothing (a shorter call still uses up a trial call);
- units = minutes - free minutes: what counts against the plan's included minutes, then is charged at the
  plan's price per minute (the monthly invoice, services.py). A long booking is split into 2-hour blocks,
  each its own session with one interpreter, so no minute counts twice;
- the interpreter earns INTERPRETER_RATE_PER_MINUTE for every minute, whatever the plan (the free trial
  minutes included: the platform covers them), paid into their wallet once.

When an interpreter can withdraw an earning (release_earnings):
- the free minutes of an institution's trial call: at once (SignConnect pays for them);
- the rest of an institution's call: it waits (a pending wallet entry) until the month is invoiced and the
  institution has paid for it, and then until INTERPRETER_EARNING_WAIT_DAYS after the call;
- a Deaf user's call (already paid from their wallet): INTERPRETER_EARNING_WAIT_DAYS after the call.
"""

import logging
import math
from collections import defaultdict
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Count, Sum
from django.utils import timezone

from apps.service_requests.models import ServiceRequest
from apps.service_requests.serializers import session_duration_minutes

from . import deaf_pricing, one_off
from .models import Invoice, SessionCharge, Subscription, UsageWindowClose
from .services import UNPAID, current_subscription, default_plan, pending_credits, trial_calls_used

logger = logging.getLogger(__name__)
Status = Subscription.Status


def session_minutes(service_request):
    minutes = session_duration_minutes(service_request)
    if minutes is None:
        return 0
    return min(minutes, settings.BILLING_MAX_SESSION_MINUTES)


def _participants(service_request):
    video = getattr(service_request, "video_session", None)
    if video is None:
        return 0
    return len({str(p) for p in (video.joined_participants or [])})


def _plan_rate(institution):
    subscription = current_subscription(institution)
    if subscription is not None:
        return subscription.rate_per_minute
    plan = default_plan()
    return plan.rate_per_minute if plan else 0


def interpreter_earning(minutes):
    """What the interpreter earns for a session this long, in whole UGX."""
    return minutes * settings.INTERPRETER_RATE_PER_MINUTE


def earning_available_at(ended_at):
    return ended_at + timedelta(days=settings.INTERPRETER_EARNING_WAIT_DAYS)


def _pay_interpreter(charge, now):
    """Put the session's earning in the interpreter's wallet, once. An institution's call waits for its invoice
    to be paid (a pending entry, see release_earnings); the free minutes of its trial call do not wait at all.
    Every other earning can be withdrawn INTERPRETER_EARNING_WAIT_DAYS after the call."""
    from apps.wallet.models import WalletEntry

    if charge.earning_entry_id or charge.free_earning_entry_id:
        return
    institution_call = charge.payer == SessionCharge.Payer.INSTITUTION
    free = min(charge.free_minutes * charge.interpreter_rate, charge.interpreter_earning) if institution_call else 0
    rest = charge.interpreter_earning - free
    fields = []
    if free:
        # A trial call's free minutes: SignConnect pays, at once. A one-off booking's prepaid minutes (Card G):
        # the money is already in, so like a Deaf user's call they wait only the days after the call.
        charge.free_earning_entry = WalletEntry.objects.create(
            user=charge.interpreter,
            kind=WalletEntry.Kind.SESSION_EARNING,
            status=WalletEntry.Status.COMPLETED,
            amount=free,
            reference=f"earning-{'trial' if charge.trial else 'prepaid'}-{charge.service_request_id}",
            description=(
                f"Session earning: {charge.free_minutes} free trial min, paid by SignConnect"
                if charge.trial
                else f"Session earning: {charge.free_minutes} min, paid in advance (one-off booking)"
            ),
            service_request_id=charge.service_request_id,
            completed_at=now,
            available_at=None if charge.trial else earning_available_at(charge.ended_at),
        )
        fields.append("free_earning_entry")
    if rest:
        minutes = charge.minutes - (charge.free_minutes if free else 0)
        charge.earning_entry = WalletEntry.objects.create(
            user=charge.interpreter,
            kind=WalletEntry.Kind.SESSION_EARNING,
            status=WalletEntry.Status.PENDING if institution_call else WalletEntry.Status.COMPLETED,
            amount=rest,
            reference=f"earning-{charge.service_request_id}",
            description=f"Session earning: {minutes} min",
            service_request_id=charge.service_request_id,
            completed_at=None if institution_call else now,
            available_at=earning_available_at(charge.ended_at),
        )
        fields.append("earning_entry")
    if fields:
        charge.save(update_fields=fields)


def _month_paid_for(charge):
    """Has the institution paid for the month this call counts in? The month must be closed (invoiced), with
    no unpaid invoice from before its end, nor its own closing invoice unpaid when it charges minutes."""
    closed = (
        UsageWindowClose.objects.filter(
            subscription__institution_id=charge.institution_id,
            window_start__lte=charge.ended_at,
            window_end__gt=charge.ended_at,
        )
        .select_related("invoice")
        .order_by("-window_start")
        .first()
    )
    if closed is None:
        return False
    unpaid = Invoice.objects.filter(institution_id=charge.institution_id, status__in=UNPAID)
    if unpaid.filter(issued_at__lt=closed.window_end).exists():
        return False
    return not (closed.overage and closed.invoice_id and closed.invoice.status in UNPAID)


def release_earnings(*, institution=None, now=None):
    """Interpreters' earnings for institution calls stop waiting once the institution has paid for that month
    (they can then be withdrawn INTERPRETER_EARNING_WAIT_DAYS after the call). Safe to repeat. Returns how
    many earnings were released."""
    from apps.notifications.services import create_notification
    from apps.wallet.models import WalletEntry

    now = now or timezone.now()
    waiting = SessionCharge.objects.filter(
        payer=SessionCharge.Payer.INSTITUTION, earning_entry__status=WalletEntry.Status.PENDING
    ).order_by("ended_at", "id")
    if institution is not None:
        waiting = waiting.filter(institution=institution)
    paid_for = defaultdict(int)
    released = 0
    for charge in waiting:
        if not _month_paid_for(charge):
            continue
        with transaction.atomic():
            entry = WalletEntry.objects.select_for_update().get(pk=charge.earning_entry_id)
            if entry.status != WalletEntry.Status.PENDING:
                continue
            entry.status = WalletEntry.Status.COMPLETED
            entry.completed_at = now
            entry.save(update_fields=["status", "completed_at"])
        paid_for[entry.user] += entry.amount
        released += 1
    for user, amount in paid_for.items():
        create_notification(
            user=user,
            title="Institution payment received",
            body=(
                f"UGX {amount:,} of your earnings from institution calls has been paid for. You can withdraw each "
                f"earning {settings.INTERPRETER_EARNING_WAIT_DAYS} days after its call."
            ),
            data={"url": "/dashboard/interpreter/wallet"},
        )
    return released


def charge_session(service_request, *, pay_interpreter=True, now=None):
    """Record what a finished session counted for, once. Returns the SessionCharge, or None if the session
    is not one this rule covers (not completed, or never started)."""
    from apps.institutions.models import InstitutionProfile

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
        return _charge_deaf_user(
            service_request, now
        )  # a Deaf user's own session: they pay

    minutes = session_minutes(service_request)
    interpreter = (
        service_request.interpreter.user if service_request.interpreter_id else None
    )
    try:
        with transaction.atomic():
            # One institution at a time, so two calls ending together cannot both be its last trial call.
            institution = InstitutionProfile.objects.select_for_update().get(
                pk=service_request.institution_id
            )
            # A one-off booking (Card G) paid for its minutes in advance: only minutes run past them count,
            # and its account has no free trial calls.
            prepaid = one_off.prepaid_minutes(service_request)
            trial = (
                not prepaid
                and not one_off.is_one_off_institution(institution)
                and trial_calls_used(institution) < settings.BILLING_TRIAL_CALLS
            )
            free = min(minutes, settings.BILLING_TRIAL_CALL_MINUTES) if trial else min(minutes, prepaid)
            rate = _plan_rate(institution)
            charge = SessionCharge.objects.create(
                service_request=service_request,
                payer=SessionCharge.Payer.INSTITUTION,
                institution=institution,
                ended_at=service_request.ended_at or now,
                minutes=minutes,
                emergency=service_request.priority == ServiceRequest.Priority.EMERGENCY,
                trial=trial,
                free_minutes=free,
                multiplier=1,
                units=minutes - free,
                plan_rate=rate,
                participants=_participants(service_request),
                interpreter=interpreter,
                interpreter_rate=settings.INTERPRETER_RATE_PER_MINUTE,
                interpreter_earning=interpreter_earning(minutes) if interpreter else 0,
            )
            if pay_interpreter and interpreter and charge.interpreter_earning:
                _pay_interpreter(charge, now)
    except IntegrityError:
        # Recorded at the same moment by another process (a session ended twice): use that one.
        return SessionCharge.objects.filter(service_request=service_request).first()
    return charge


def deaf_minutes(service_request, now=None):
    """What a Deaf user's call counts for: interpreter accepted -> call ended, rounded UP to the next
    minute, at least 1, never more than BILLING_MAX_SESSION_MINUTES. 0 if it never started."""
    if service_request.assigned_at is None:
        return 0
    ended = service_request.ended_at or now or timezone.now()
    seconds = max(
        0, round((ended - service_request.assigned_at).total_seconds())
    )  # whole seconds
    return min(max(1, math.ceil(seconds / 60)), settings.BILLING_MAX_SESSION_MINUTES)


def call_limit_minutes(service_request, available):
    """The longest a Deaf user's call can run on what is in their wallet: the free trial minutes (if this is
    one of their trial calls) plus the minutes the balance pays for."""
    user = service_request.requester
    free = (
        settings.BILLING_TRIAL_CALL_MINUTES
        if deaf_pricing.trial_calls_left(user) > 0
        else 0
    )
    rate = deaf_pricing.rate_per_minute()
    paid = max(0, available) // rate if rate else settings.BILLING_MAX_SESSION_MINUTES
    return min(free + paid, settings.BILLING_MAX_SESSION_MINUTES)


def end_calls_out_of_money(now=None):
    """End every running Deaf-user call whose wallet can no longer pay for the next minute. Run by the
    request sweep (about once a minute), so a call can run on for up to a minute past the limit; the platform
    covers that (see _charge_deaf_user). Emergencies are never cut off."""
    from apps.service_requests.services import end_session
    from apps.wallet import services as wallet

    now = now or timezone.now()
    running = ServiceRequest.objects.filter(
        status=ServiceRequest.Status.ASSIGNED,
        institution__isnull=True,
        assigned_at__isnull=False,
    ).exclude(priority=ServiceRequest.Priority.EMERGENCY)
    ended = 0
    for service_request in running.select_related("requester"):
        limit = call_limit_minutes(
            service_request, wallet.balance(service_request.requester)["available"]
        )
        if now >= service_request.assigned_at + timedelta(minutes=limit):
            try:
                end_session(service_request)
                ended += 1
            except Exception:  # noqa: BLE001 (one call failing to end must not stop the others)
                logger.exception(
                    "Could not end call %s when its wallet ran out", service_request.pk
                )
    return ended


def _charge_deaf_user(service_request, now):
    """A Deaf user's call has ended: price it, take the money from their wallet, credit the interpreter.

    The wallet is locked while this happens, so two calls ending at once cannot spend the same money. What
    is taken is never more than the balance (the wallet never goes below 0); if the call ran past what the
    wallet could pay, the platform covers the rest, and the interpreter is still credited in full.
    """
    from apps.wallet import services as wallet
    from apps.wallet.models import WalletEntry

    user = service_request.requester
    interpreter = (
        service_request.interpreter.user if service_request.interpreter_id else None
    )
    minutes = deaf_minutes(service_request, now)
    Status = SessionCharge.PaymentStatus
    try:
        with transaction.atomic():
            # One person at a time, so two calls ending together cannot both be the last trial call or
            # spend the same money.
            get_user_model().objects.select_for_update().get(pk=user.pk)
            p = deaf_pricing.price(user, minutes)
            taken = min(p.amount_due, max(0, wallet.balance(user)["available"]))
            charge = SessionCharge.objects.create(
                service_request=service_request,
                payer=SessionCharge.Payer.DEAF_USER,
                deaf_user=user,
                ended_at=service_request.ended_at or now,
                minutes=minutes,
                emergency=service_request.priority == ServiceRequest.Priority.EMERGENCY,
                trial=p.trial,
                free_minutes=p.free_minutes,
                paid_minutes=p.paid_minutes,
                units=p.paid_minutes,
                plan_rate=p.rate,
                participants=_participants(service_request),
                interpreter=interpreter,
                interpreter_rate=settings.INTERPRETER_RATE_PER_MINUTE,
                interpreter_earning=p.interpreter_earning if interpreter else 0,
                session_value=p.amount_due,
                platform_fee=p.platform_fee,
                free_cost=p.free_cost,
                amount_due=taken,
                payment_status=Status.PAID if taken else Status.NOT_REQUIRED,
                payment_message=(
                    f"Short by UGX {p.amount_due - taken:,}, covered by the platform"
                    if taken < p.amount_due
                    else ""
                ),
                paid_at=now if taken else None,
            )
            if taken:
                WalletEntry.objects.create(
                    user=user,
                    kind=WalletEntry.Kind.SESSION_CHARGE,
                    status=WalletEntry.Status.COMPLETED,
                    amount=-taken,
                    reference=f"charge-{service_request.pk}",
                    description=f"Call: {minutes} min",
                    service_request=service_request,
                    completed_at=now,
                )
            if interpreter and charge.interpreter_earning:
                _pay_interpreter(charge, now)
    except IntegrityError:
        return SessionCharge.objects.filter(service_request=service_request).first()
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
        from .limits import check_low_minutes_safely

        check_low_minutes_safely(charge.institution)


# --- usage ---


def usage(institution, now=None, *, recent=50):
    """The institution administrator's usage this month: minutes counted against the plan, what is left
    or charged extra, the free trial calls, and minutes by staff member and by session. None without a
    plan."""
    from .limits import access_problem, emergency_calls_left

    now = now or timezone.now()
    subscription = current_subscription(institution)
    if subscription is None:
        return None
    start, end = subscription.current_period_start, subscription.current_period_end
    charges = SessionCharge.objects.filter(
        institution=institution, ended_at__gte=start, ended_at__lt=end
    )
    used = charges.aggregate(total=Sum("units"))["total"] or 0
    included = subscription.minutes_per_month
    rate = subscription.rate_per_minute
    credited = sum(c.minutes for c in pending_credits(institution, end))
    extra = max(0, used - included - credited)
    problem = access_problem(institution, now)
    trial_used = trial_calls_used(institution)

    by_staff = (
        charges.values(
            "service_request__requester_id",
            "service_request__requester__full_name",
            "service_request__requester__institution_staff__job_title",
        )
        .annotate(minutes=Sum("units"), sessions=Count("id"))
        .order_by("-minutes", "service_request__requester__full_name")
    )
    sessions = charges.select_related("service_request__requester").order_by(
        "-ended_at", "-id"
    )[:recent]
    return {
        "plan": subscription.plan.name,
        "fee": subscription.price,
        "rate": rate,
        "window_start": start,
        "window_end": end,
        # Calendar days in Kampala time: on 2 Dec a month ending 1 Jan has 30 days left.
        "days_left": max(0, (timezone.localdate(end) - timezone.localdate(now)).days),
        "included": included,
        "used": used,
        "remaining": max(0, included + credited - used),
        # Minutes SignConnect gave back this month (they come off the minutes charged).
        "credited": credited,
        "percent": min(100, round(used * 100 / included)) if included else 0,
        "extra": extra,
        "extra_charge": extra * rate,
        "low": bool(included)
        and max(0, included - used) <= settings.BILLING_LOW_MINUTES_WARNING,
        "long_calls": sum(1 for c in charges if c.multiplier > 1),
        "trial": {
            "calls_total": settings.BILLING_TRIAL_CALLS,
            "calls_used": min(trial_used, settings.BILLING_TRIAL_CALLS),
            "calls_left": max(0, settings.BILLING_TRIAL_CALLS - trial_used),
            "minutes_per_call": settings.BILLING_TRIAL_CALL_MINUTES,
        },
        # Whether normal calls are paused now and why, and how many emergency calls are left.
        "limited": {"code": problem.code, "message": problem.message}
        if problem
        else None,
        "emergency_calls_left": emergency_calls_left(institution, now)
        if problem
        else None,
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
                "counted": charge.units,
                "emergency": charge.emergency,
                "long_call": charge.multiplier > 1,
                "trial": charge.trial,
            }
            for charge in sessions
        ],
    }
