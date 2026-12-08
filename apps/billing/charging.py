"""The one charging rule: what a finished session counts for, and an institution's usage (pricing v2).

Whoever started the call pays:
- staff or an administrator of an institution (the request carries the institution, including sessions
  they booked): the session counts against the institution's plan. The Deaf client with them never pays.
- a Deaf user, for themselves from their own dashboard: not charged here (their pay-as-you-go pricing is
  apps/billing/pricing.py).

For an institution session:
- minutes: the duration the Sessions pages show (interpreter accepted -> call ended, nearest minute,
  at least 1), never more than BILLING_MAX_SESSION_MINUTES (a call left running);
- one of the institution's first BILLING_TRIAL_CALLS sessions is a free trial call: its first
  BILLING_TRIAL_CALL_MINUTES cost nothing (a shorter call still uses up a trial call);
- a call longer than BILLING_LONG_CALL_MINUTES needs two interpreters: every minute counts
  BILLING_LONG_CALL_MULTIPLIER times;
- units = (minutes - free minutes) x multiplier: what counts against the plan's included minutes, then is
  charged at the plan's price per minute (the monthly invoice, services.py);
- the interpreters share INTERPRETER_SHARE_PERCENT of minutes x multiplier x the plan's price per minute
  (the free trial minutes included: the platform covers them), paid into their wallets once.
"""

import logging

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Count, Sum
from django.utils import timezone

from apps.service_requests.models import ServiceRequest
from apps.service_requests.serializers import session_duration_minutes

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


def interpreter_earning(minutes, multiplier, rate):
    """The interpreters' share of a session, in whole UGX."""
    return (minutes * multiplier * rate * settings.INTERPRETER_SHARE_PERCENT + 50) // 100


def _pay_interpreter(charge, now):
    from apps.wallet.models import WalletEntry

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
    is not one this rule covers (not completed, never started, or a Deaf user's own session)."""
    from apps.institutions.models import InstitutionProfile

    now = now or timezone.now()
    if service_request.status != ServiceRequest.Status.COMPLETED or service_request.assigned_at is None:
        return None
    if not service_request.institution_id:
        return None  # a Deaf user's own session: their own pricing, not the institution's

    existing = SessionCharge.objects.filter(service_request=service_request).first()
    if existing:
        return existing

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
                interpreter_rate=rate,
                interpreter_earning=interpreter_earning(minutes, multiplier, rate) if interpreter else 0,
            )
            if pay_interpreter and interpreter and charge.interpreter_earning:
                _pay_interpreter(charge, now)
    except IntegrityError:
        # Recorded at the same moment by another process (a session ended twice): use that one.
        return SessionCharge.objects.filter(service_request=service_request).first()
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
