"""The one charging rule: what a finished session counts for, and an institution's usage (pricing v2).

Whoever started the call pays:
- staff or an administrator of an institution (the request carries the institution, including sessions
  they booked): the session counts against the institution's plan. The Deaf client with them never pays.
- a Deaf user, for themselves from their own dashboard: priced by pricing.quote and collected from their
  mobile money number (collection.py). The interpreter is credited once the money is collected, or at once
  when there is nothing to collect (a free first session).

For an institution session:
- minutes: the duration the Sessions pages show (interpreter accepted -> call ended, nearest minute,
  at least 1), never more than BILLING_MAX_SESSION_MINUTES (a call left running);
- one of the institution's first BILLING_TRIAL_CALLS sessions is a free trial call: its first
  BILLING_TRIAL_CALL_MINUTES cost nothing (a shorter call still uses up a trial call);
- a call longer than BILLING_LONG_CALL_MINUTES needs two interpreters: every minute counts
  BILLING_LONG_CALL_MULTIPLIER times;
- units = (minutes - free minutes) x multiplier: what counts against the plan's included minutes, then is
  charged at the plan's price per minute (the monthly invoice, services.py);
- the interpreters earn INTERPRETER_RATE_PER_MINUTE for minutes x multiplier, whatever the plan (the free
  trial minutes included: the platform covers them), paid into their wallets once.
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
from .services import current_subscription, default_plan, trial_calls_used

logger = logging.getLogger(__name__)
Status = Subscription.Status


def session_minutes(service_request):
    minutes = session_duration_minutes(service_request)
    if minutes is None:
        return 0
    return min(minutes, settings.BILLING_MAX_SESSION_MINUTES)


def multiplier_for(minutes):
    """Calls over the long-call length need two interpreters and count double."""
    return settings.BILLING_LONG_CALL_MULTIPLIER if minutes > settings.BILLING_LONG_CALL_MINUTES else 1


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


def interpreter_earning(minutes, multiplier):
    """What the interpreters earn for a session, in whole UGX: a flat rate per minute."""
    return minutes * multiplier * settings.INTERPRETER_RATE_PER_MINUTE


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
        description=f"Session earning: {charge.minutes} min"
        + (f" ({charge.multiplier} interpreters' rate)" if charge.multiplier > 1 else ""),
        service_request_id=charge.service_request_id,
        completed_at=now,
    )
    charge.earning_entry = entry
    charge.save(update_fields=["earning_entry"])


def charge_session(service_request, *, pay_interpreter=True, now=None):
    """Record what a finished session counted for, once. Returns the SessionCharge, or None if the session
    is not one this rule covers (not completed, or never started)."""
    from apps.institutions.models import InstitutionProfile

    now = now or timezone.now()
    if service_request.status != ServiceRequest.Status.COMPLETED or service_request.assigned_at is None:
        return None
    existing = SessionCharge.objects.filter(service_request=service_request).first()
    if existing:
        return existing
    if not service_request.institution_id:
        return _charge_deaf_user(service_request, now)  # a Deaf user's own session: they pay

    minutes = session_minutes(service_request)
    multiplier = multiplier_for(minutes)
    interpreter = service_request.interpreter.user if service_request.interpreter_id else None
    try:
        with transaction.atomic():
            # One institution at a time, so two calls ending together cannot both be its last trial call.
            institution = InstitutionProfile.objects.select_for_update().get(pk=service_request.institution_id)
            trial = trial_calls_used(institution) < settings.BILLING_TRIAL_CALLS
            free = min(minutes, settings.BILLING_TRIAL_CALL_MINUTES) if trial else 0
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
                multiplier=multiplier,
                units=(minutes - free) * multiplier,
                plan_rate=rate,
                participants=_participants(service_request),
                interpreter=interpreter,
                interpreter_rate=settings.INTERPRETER_RATE_PER_MINUTE,
                interpreter_earning=interpreter_earning(minutes, multiplier) if interpreter else 0,
            )
            if pay_interpreter and interpreter and charge.interpreter_earning:
                _pay_interpreter(charge, now)
    except IntegrityError:
        # Recorded at the same moment by another process (a session ended twice): use that one.
        return SessionCharge.objects.filter(service_request=service_request).first()
    return charge


def subsidy_minutes_left(user, now):
    """What is left of the person's free subsidy minutes this calendar month."""
    month_start = timezone.localtime(now).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    used = (
        SessionCharge.objects.filter(deaf_user=user, ended_at__gte=month_start).aggregate(
            total=Sum("subsidised_minutes")
        )["total"]
        or 0
    )
    return max(0, settings.SUBSIDY_FREE_MINUTES_PER_MONTH - used)


def _charge_deaf_user(service_request, now):
    """Price a Deaf user's own session, record it once, then try to collect it."""
    user = service_request.requester
    interpreter = service_request.interpreter.user if service_request.interpreter_id else None
    minutes = session_minutes(service_request)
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
                participants=_participants(service_request),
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
    charge.payment_reference = charge.payment_reference or f"session-{charge.service_request_id}"
    result = provider.charge(
        phone=method.phone_number,
        network=method.network,
        amount=charge.amount_due,
        reference=f"{charge.payment_reference}-{timezone.now():%H%M%S%f}",
    )
    if not result.ok:
        charge.payment_status = Status.FAILED
        charge.payment_message = result.message[:200]
        charge.save(update_fields=["payment_status", "payment_message", "payment_reference"])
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
        logger.exception("Could not record the charge for session %s", service_request.pk)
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
    charges = SessionCharge.objects.filter(institution=institution, ended_at__gte=start, ended_at__lt=end)
    used = charges.aggregate(total=Sum("units"))["total"] or 0
    included = subscription.minutes_per_month
    rate = subscription.rate_per_minute
    extra = max(0, used - included)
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
    sessions = charges.select_related("service_request__requester").order_by("-ended_at", "-id")[:recent]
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
        "remaining": max(0, included - used),
        "percent": min(100, round(used * 100 / included)) if included else 0,
        "extra": extra,
        "extra_charge": extra * rate,
        "low": bool(included) and max(0, included - used) <= settings.BILLING_LOW_MINUTES_WARNING,
        "long_calls": sum(1 for c in charges if c.multiplier > 1),
        "trial": {
            "calls_total": settings.BILLING_TRIAL_CALLS,
            "calls_used": min(trial_used, settings.BILLING_TRIAL_CALLS),
            "calls_left": max(0, settings.BILLING_TRIAL_CALLS - trial_used),
            "minutes_per_call": settings.BILLING_TRIAL_CALL_MINUTES,
        },
        # Whether normal calls are paused now and why, and how many emergency calls are left.
        "limited": {"code": problem.code, "message": problem.message} if problem else None,
        "emergency_calls_left": emergency_calls_left(institution, now) if problem else None,
        "by_staff": [
            {
                "staff_id": row["service_request__requester_id"],
                "name": row["service_request__requester__full_name"] or "Former staff member",
                "department": row["service_request__requester__institution_staff__job_title"] or "",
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
