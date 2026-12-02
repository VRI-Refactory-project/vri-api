"""Batch 3: what an institution may still use, the alerts on the way there, extra minutes and overage.

- **Emergencies are never limited**, by anything here.
- A non-emergency session (started now, or booked ahead) is refused when:
  1. the institution has no plan, but only once BILLING_REQUIRE_PLAN is turned on;
  2. one of its invoices is more than BILLING_OVERDUE_GRACE_DAYS past its due date;
  3. this month's minutes (or the trial's) are used up, top-ups included.
  Sessions booked earlier are honoured: joining a booked session is never refused.
- At BILLING_USAGE_WARNING_PERCENT and at 100% of the month's minutes the institution is told once:
  an alert on its dashboard, a notification to its administrators and an email to its billing contact.
- Top-ups: extra minutes, added at once, invoiced at once, usable until the billing period ends. They
  are used only after the month's plan minutes.
- When a month closes, minutes over the plan (and over any top-up minutes left) are invoiced at
  BILLING_OVERAGE_RATE_PER_MINUTE. The free trial is never charged for overage.
"""

import logging
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone

from apps.audit import services as audit
from apps.audit.models import AuditLog

from .charging import minutes_used, usage_window
from .models import BillingAlert, Invoice, Subscription, TopUp, UsageWindowClose
from .services import BillingError, _day, _tell_institution, current_subscription, issue_invoice, ugx

logger = logging.getLogger("apps.billing")
Status = Subscription.Status


class BillingBlocked(Exception):
    """A non-emergency session is not allowed now. `code` is for the app; the message is for the person."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


# --- top-up packs ------------------------------------------------------------------------------------


def topup_packs():
    """The packs on offer, from BILLING_TOPUP_PACKS ("minutes:price,..."), smallest first."""
    packs = []
    for part in (settings.BILLING_TOPUP_PACKS or "").split(","):
        minutes, _, price = part.strip().partition(":")
        if minutes.strip().isdigit() and price.strip().isdigit() and int(minutes) > 0:
            packs.append({"minutes": int(minutes), "price": int(price)})
    return sorted(packs, key=lambda pack: pack["minutes"])


# --- the allowance ---------------------------------------------------------------------------------


def _topups_bought(subscription, until):
    """Minutes bought in the current billing period, up to `until`."""
    return (
        TopUp.objects.filter(
            subscription=subscription, created_at__gte=subscription.current_period_start, created_at__lt=until
        ).aggregate(total=Sum("minutes"))["total"]
        or 0
    )


def _topups_used_before(subscription, moment):
    """Top-up minutes already used by the months of this period that closed before `moment`."""
    return (
        UsageWindowClose.objects.filter(
            subscription=subscription,
            window_start__gte=subscription.current_period_start,
            window_end__lte=moment,
        ).aggregate(total=Sum("topup_used"))["total"]
        or 0
    )


def allowance(subscription, now=None):
    """This month's (or the trial's) minutes: the plan's, top-up minutes left, what is used so far."""
    now = now or timezone.now()
    start, end, plan_minutes = usage_window(subscription, now)
    topup_left = 0
    if subscription.status != Status.TRIAL:
        topup_left = max(0, _topups_bought(subscription, now) - _topups_used_before(subscription, start))
    used = minutes_used(subscription.institution, start, end)
    return {
        "window_start": start,
        "window_end": end,
        "plan_minutes": plan_minutes,
        "topup_minutes": topup_left,
        "total": plan_minutes + topup_left,
        "used": used,
    }


# --- may a session start? ------------------------------------------------------------------------------


def _no_plan():
    return BillingBlocked(
        "no_plan",
        "Your institution does not have a SignConnect plan yet. Emergency requests still work. "
        "Ask your administrator to choose a plan on the Billing page.",
    )


def _overdue():
    return BillingBlocked(
        "invoice_overdue",
        "Your institution has an invoice that is long overdue. Until it is paid only emergency requests "
        "work. Ask your administrator.",
    )


def _used_up(trial, end):
    if trial:
        return BillingBlocked(
            "minutes_used_up",
            "Your institution has used all its free trial minutes. Emergency requests still work. "
            f"More minutes come with the plan when the trial ends on {_day(end)}.",
        )
    return BillingBlocked(
        "minutes_used_up",
        "Your institution has used all its minutes for this month. Emergency requests still work. "
        "Ask your administrator to add more minutes on the Billing page.",
    )


def long_overdue_invoices(institution, now=None):
    today = timezone.localdate(now or timezone.now())
    return Invoice.objects.filter(
        institution=institution,
        status=Invoice.Status.OVERDUE,
        due_date__lt=today - timedelta(days=settings.BILLING_OVERDUE_GRACE_DAYS),
    )


def access_problem(institution, now=None):
    """Why a non-emergency session cannot start now (a BillingBlocked), or None when it can."""
    now = now or timezone.now()
    subscription = current_subscription(institution)
    if subscription is None:
        return _no_plan() if settings.BILLING_REQUIRE_PLAN else None
    if long_overdue_invoices(institution, now).exists():
        return _overdue()
    minutes = allowance(subscription, now)
    if minutes["used"] >= minutes["total"]:
        return _used_up(subscription.status == Status.TRIAL, minutes["window_end"])
    return None


def ensure_may_start(institution, *, emergency, now=None):
    """Raise BillingBlocked when billing does not allow a non-emergency session. Never for emergencies,
    never for people outside an institution."""
    if emergency or institution is None:
        return
    problem = access_problem(institution, now)
    if problem:
        raise problem


# --- alerts --------------------------------------------------------------------------------------------


def _alert_once(institution, kind, key, title, message, *, severity, email_subject, email_body):
    """Tell the institution once (dashboard alert, administrators' notifications, billing email)."""
    from apps.institutions.models import InstitutionAlert

    try:
        with transaction.atomic():
            BillingAlert.objects.create(institution=institution, kind=kind, key=key)
    except IntegrityError:
        return False  # already told
    InstitutionAlert.objects.create(institution=institution, title=title, message=message, severity=severity)
    transaction.on_commit(lambda: _tell_institution(institution, email_subject, email_body))
    return True


def check_usage_alerts(institution, now=None):
    """After a session: warn at the warning percent and at 100% of the month's minutes, once each."""
    from apps.institutions.models import InstitutionAlert

    now = now or timezone.now()
    subscription = current_subscription(institution)
    if subscription is None:
        return
    minutes = allowance(subscription, now)
    total, used = minutes["total"], minutes["used"]
    if not total:
        return
    key = minutes["window_start"].isoformat()[:19]
    trial = subscription.status == Status.TRIAL
    which = "free trial" if trial else "month"
    period = f"{_day(minutes['window_start'])} to {_day(minutes['window_end'])}"
    if used >= total:
        more = (
            f"More minutes come with the plan when the trial ends on {_day(minutes['window_end'])}."
            if trial
            else "You can buy more minutes on the Billing page."
        )
        _alert_once(
            institution,
            BillingAlert.Kind.USAGE_100,
            key,
            "All minutes used",
            f"Your staff have used all {total:,} minutes for this {which} ({period}). Only emergency "
            f"sessions work until then. {more}",
            severity=InstitutionAlert.Severity.URGENT,
            email_subject="Your SignConnect minutes are used up",
            email_body=(
                f"Hello,\n\nYour staff have used all {total:,} SignConnect minutes for this {which} "
                f"({period}).\n\nUntil it ends, only emergency sessions can be started. Emergency sessions "
                f"always work. {more}\n"
            ),
        )
    elif used * 100 >= total * settings.BILLING_USAGE_WARNING_PERCENT:
        _alert_once(
            institution,
            BillingAlert.Kind.USAGE_80,
            key,
            f"{settings.BILLING_USAGE_WARNING_PERCENT}% of minutes used",
            f"Your staff have used {used:,} of {total:,} minutes for this {which} ({period}).",
            severity=InstitutionAlert.Severity.WARNING,
            email_subject=f"You have used {settings.BILLING_USAGE_WARNING_PERCENT}% of your SignConnect minutes",
            email_body=(
                f"Hello,\n\nYour staff have used {used:,} of {total:,} SignConnect minutes for this {which} "
                f"({period}).\n\nWhen they are used up, only emergency sessions can be started until the "
                f"{which} ends. Emergency sessions always work."
                + ("" if trial else " You can buy more minutes on the Billing page.")
                + "\n"
            ),
        )


def check_usage_alerts_safely(institution):
    try:
        check_usage_alerts(institution)
    except Exception:  # noqa: BLE001 (logged; alerts must never get in the way of a session)
        logger.exception("billing_usage_alert_failed institution=%s", getattr(institution, "pk", None))


def alert_long_overdue(now=None):
    """Tell each institution once per invoice that it is now limited to emergencies (the sweep)."""
    from apps.institutions.models import InstitutionAlert

    today = timezone.localdate(now or timezone.now())
    told = 0
    for invoice in Invoice.objects.filter(
        status=Invoice.Status.OVERDUE,
        due_date__lt=today - timedelta(days=settings.BILLING_OVERDUE_GRACE_DAYS),
    ).select_related("institution"):
        if _alert_once(
            invoice.institution,
            BillingAlert.Kind.OVERDUE_LIMIT,
            invoice.number,
            "Only emergency sessions until an invoice is paid",
            f"Invoice {invoice.number} ({ugx(invoice.total)}) is more than "
            f"{settings.BILLING_OVERDUE_GRACE_DAYS} days overdue. Until it is paid, only emergency sessions "
            "can be started.",
            severity=InstitutionAlert.Severity.URGENT,
            email_subject=f"Invoice {invoice.number}: only emergency sessions until it is paid",
            email_body=(
                f"Hello,\n\nInvoice {invoice.number} ({ugx(invoice.total)}) was due on "
                f"{invoice.due_date:%d %b %Y} and is now more than {settings.BILLING_OVERDUE_GRACE_DAYS} "
                "days overdue.\n\nUntil it is paid, your staff can only start emergency sessions. Emergency "
                "sessions always work. Please pay by bank transfer, quoting the invoice number. If you have "
                "already paid, please contact SignConnect so we can match your payment.\n"
            ),
        ):
            told += 1
    return told


# --- top-ups -------------------------------------------------------------------------------------------


def buy_topup(subscription, minutes, user, *, request=None, now=None):
    """Add `minutes` (one of the packs) at once and invoice them at once."""
    now = now or timezone.now()
    pack = next((p for p in topup_packs() if p["minutes"] == minutes), None)
    if pack is None:
        raise BillingError("Choose one of the minute packs on offer.")
    with transaction.atomic():
        subscription = Subscription.objects.select_for_update().get(pk=subscription.pk)
        if subscription.status == Status.TRIAL:
            raise BillingError("Extra minutes can be bought once the free trial has ended.")
        if subscription.status not in (Status.ACTIVE, Status.PAST_DUE) or subscription.current_period_end <= now:
            raise BillingError("This subscription has ended.")
        valid_until = subscription.current_period_end
        invoice = issue_invoice(
            subscription.institution,
            [(f"Extra minutes: {pack['minutes']:,} minutes, usable until {_day(valid_until)}", 1, pack["price"])],
            subscription=subscription,
            now=now,
            kind=Invoice.Kind.TOPUP,
        )
        topup = TopUp.objects.create(
            subscription=subscription,
            institution=subscription.institution,
            minutes=pack["minutes"],
            price=pack["price"],
            valid_until=valid_until,
            invoice=invoice,
            bought_by=user,
            created_at=now,
        )
        audit.record(
            AuditLog.Event.TOPUP_BOUGHT,
            user,
            request,
            details={
                "institution_id": subscription.institution_id,
                "minutes": pack["minutes"],
                "invoice": invoice.number,
            },
        )
    return topup


# --- closing a month: overage ------------------------------------------------------------------------


def _overage_line(close):
    rate = settings.BILLING_OVERAGE_RATE_PER_MINUTE
    return (
        f"Minutes over the plan, {_day(close.window_start)} to {_day(close.window_end)}: "
        f"{close.used:,} used of {close.plan_minutes:,} plan minutes"
        + (f" and {close.topup_used:,} extra minutes" if close.topup_used else ""),
        close.overage,
        rate,
    )


def close_window(subscription, start, end, plan_minutes, now):
    """Close one month: work out top-up minutes used and overage, and invoice any overage. Once."""
    if UsageWindowClose.objects.filter(subscription=subscription, window_start=start).exists():
        return None
    used = minutes_used(subscription.institution, start, end)
    available = max(0, _topups_bought(subscription, end) - _topups_used_before(subscription, start))
    excess = max(0, used - plan_minutes)
    topup_used = min(excess, available)
    close = UsageWindowClose.objects.create(
        subscription=subscription,
        window_start=start,
        window_end=end,
        plan_minutes=plan_minutes,
        used=used,
        topup_used=topup_used,
        overage=excess - topup_used,
    )
    if close.overage:
        close.invoice = issue_invoice(
            subscription.institution,
            [_overage_line(close)],
            subscription=subscription,
            now=now,
            kind=Invoice.Kind.OVERAGE,
        )
        close.save(update_fields=["invoice"])
    return close


def close_finished_windows(now=None):
    """The sweep, before periods roll over: close every month of an active subscription that has ended."""
    now = now or timezone.now()
    closed = 0
    for pk in Subscription.objects.filter(status__in=(Status.ACTIVE, Status.PAST_DUE)).values_list("pk", flat=True):
        with transaction.atomic():
            subscription = (
                Subscription.objects.select_for_update(of=("self",)).select_related("institution").get(pk=pk)
            )
            cursor = max(
                subscription.usage_closed_until or subscription.current_period_start,
                subscription.current_period_start,
            )
            while True:
                start, end, plan_minutes = usage_window(subscription, cursor)
                if end > now or end <= start:  # not over yet, or nothing left of this period
                    break
                if close_window(subscription, start, end, plan_minutes, now):
                    closed += 1
                subscription.usage_closed_until = end
                cursor = end
                if end >= subscription.current_period_end:
                    break
            subscription.save(update_fields=["usage_closed_until"])
    return closed
