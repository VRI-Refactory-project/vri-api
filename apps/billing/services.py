"""The billing rules: plans, plan changes, the monthly invoice and the sweep (pricing v2).

Pricing v2 follows the client's package pricing:
- Every approved institution is on a plan. It starts on the default plan (Starter: no fee, every
  minute charged), and can move to a plan with a monthly fee and minutes included (Standard, Premium).
- Every new institution gets BILLING_TRIAL_CALLS free trial calls, each free up to
  BILLING_TRIAL_CALL_MINUTES (charging.py).
- Minutes beyond the included ones are charged at the plan's price per minute. Long bookings are split
  into 2-hour blocks with one interpreter each, so every minute counts once.
- Billing is monthly. When a month ends, one invoice: the minutes used beyond the included ones (with
  the free trial calls listed), and the next month's fee in advance.
- Upgrading (to a higher fee) starts at once: the month so far is invoiced and a new month starts with
  the new plan's fee. Downgrading applies from the next month. Cancelling a plan with a fee moves the
  institution back to the default plan when the month ends: it never loses access.
- Invoices are paid by bank transfer within BILLING_PAYMENT_TERMS_DAYS. An invoice more than
  BILLING_OVERDUE_GRACE_DAYS overdue pauses normal calls until it is paid, with a few emergency calls
  allowed (limits.py).
"""

import calendar
import logging
from datetime import datetime, time, timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Count, Sum
from django.utils import timezone

from apps.audit import services as audit
from apps.audit.models import AuditLog
from apps.core.emailing import branded_html, send_branded_email
from apps.notifications.services import create_notification

from .models import (
    BillingDetails,
    BillingPeriod,
    Invoice,
    InvoiceCounter,
    InvoiceLine,
    MinuteCredit,
    MoneyAccount,
    Plan,
    SessionCharge,
    Subscription,
    UsageWindowClose,
)

logger = logging.getLogger("apps.billing")

Status = Subscription.Status
OPEN = (Status.TRIAL, Status.ACTIVE, Status.PAST_DUE)
UNPAID = (Invoice.Status.ISSUED, Invoice.Status.OVERDUE)


class BillingError(Exception):
    """The billing action is not allowed. The message is safe to show."""


# --- dates and money ---------------------------------------------------------------------------


def add_months(moment, months):
    """The same day and time `months` later, on the last day of the month when that day does not exist."""
    local = timezone.localtime(moment)
    month_index = local.month - 1 + months
    year, month = local.year + month_index // 12, month_index % 12 + 1
    day = min(local.day, calendar.monthrange(year, month)[1])
    return local.replace(year=year, month=month, day=day)


def period_end(start, period=BillingPeriod.MONTHLY):
    """Billing is monthly (pricing v2). The annual length is kept for subscriptions made before it."""
    return add_months(start, 12 if period == BillingPeriod.ANNUAL else 1)


def wht_for(total, percent=None):
    """The withholding tax an institution may deduct from an invoice, in whole UGX, rounded half up."""
    percent = settings.BILLING_WHT_PERCENT if percent is None else percent
    return (total * percent + 50) // 100


def _day(moment):
    return timezone.localtime(moment).strftime("%d %b %Y").lstrip("0")


def ugx(amount):
    return f"UGX {amount:,}"


# --- who is billed and told ----------------------------------------------------------------------


def billing_email(institution):
    details = BillingDetails.objects.filter(institution=institution).first()
    return (details.billing_email if details and details.billing_email else "") or institution.user.email


def _bill_to(institution):
    details = BillingDetails.objects.filter(institution=institution).first()
    return {
        "bill_to_name": institution.organisation_name,
        "bill_to_email": billing_email(institution),
        "bill_to_address": details.address if details else "",
        "bill_to_tin": details.tin if details else "",
    }


def _members(institution, role):
    from apps.institutions.models import InstitutionStaff

    return [
        m.user
        for m in InstitutionStaff.objects.select_related("user").filter(
            institution=institution, role=role, is_active=True, revoked_at__isnull=True
        )
    ]


def _admins(institution):
    from apps.institutions.models import StaffRole

    return _members(institution, StaffRole.ADMIN)


def _staff(institution):
    from apps.institutions.models import StaffRole

    return _members(institution, StaffRole.STAFF)


def _billing_page():
    return f"{settings.FRONTEND_URL.rstrip('/')}/dashboard/institution/billing"


def _tell_institution(institution, subject, body, *, button_label="Open Billing"):
    """Email the institution's billing contact and notify its administrators in the app.

    Billing must keep going when email is down, so a failed email is only logged.
    """
    paragraphs = [part.strip() for part in body.split("\n\n") if part.strip()]
    summary = paragraphs[1] if len(paragraphs) > 1 else paragraphs[0]  # skip the "Hello," line
    from .one_off import is_one_off_institution

    for user in _admins(institution):
        create_notification(user=user, title=subject, body=summary, data={"screen": "billing"})
    to = billing_email(institution)
    if not to:
        return
    # An organisation that booked once has no sign-in, so no button to a Billing page it cannot open.
    button = None if is_one_off_institution(institution) else (button_label, _billing_page())
    try:
        html = branded_html(body, icon="invoice", button=button)
        send_branded_email(subject, body, html, to, institution.organisation_name, log=logger)
    except Exception:  # email down, bad address, ...
        logger.exception("billing_email_failed institution=%s subject=%s", institution.pk, subject)


def _tell_staff(institution, title, body):
    """An in-app notice to every staff member (no prices: staff never see billing)."""
    for user in _staff(institution):
        create_notification(user=user, title=title, body=body, data={"screen": "home"})


# --- plans and subscriptions ---------------------------------------------------------------------


def active_plans():
    return Plan.objects.filter(is_active=True)


def default_plan():
    """The plan every approved institution starts on (Starter, pay as you go)."""
    return (
        Plan.objects.filter(is_default=True, is_active=True).first()
        or Plan.objects.filter(is_active=True, monthly_price=0).order_by("sort_order", "id").first()
    )


def current_subscription(institution):
    """The institution's open subscription, or None."""
    return (
        Subscription.objects.select_related("plan", "next_plan")
        .filter(institution=institution, status__in=OPEN)
        .first()
    )


def _copy_plan(subscription, plan):
    subscription.plan = plan
    subscription.billing_period = BillingPeriod.MONTHLY
    subscription.minutes_per_month = plan.minutes_per_month
    subscription.price = plan.monthly_price
    subscription.rate_per_minute = plan.rate_per_minute


def fee_line(plan_name, minutes, rate, start, end):
    included = f"{minutes:,} minutes included" if minutes else "no minutes included"
    return (
        f"{plan_name} plan, {_day(start)} to {_day(end)}: {included}, then UGX {rate:,} per minute"
    )


def _open(institution, plan, user, now):
    """A new subscription on `plan`, starting now, for one month. Its fee (if any) is invoiced at once."""
    subscription = Subscription(
        institution=institution,
        status=Status.ACTIVE,
        current_period_start=now,
        current_period_end=add_months(now, 1),
        started_by=user,
    )
    _copy_plan(subscription, plan)
    subscription.save()
    if subscription.price:
        issue_invoice(
            institution,
            [(fee_line(plan.name, plan.minutes_per_month, plan.rate_per_minute, now, subscription.current_period_end),
              1, subscription.price)],
            subscription=subscription,
            period=(now, subscription.current_period_end),
            now=now,
        )
    return subscription


def ensure_default_subscription(institution, now=None):
    """Put an approved institution with no plan on the default plan. Returns its subscription."""
    from apps.institutions.models import InstitutionStatus

    now = now or timezone.now()
    if institution.status != InstitutionStatus.APPROVED:
        return None
    plan = default_plan()
    if plan is None:
        return current_subscription(institution)
    with transaction.atomic():
        list(Subscription.objects.select_for_update().filter(institution=institution))
        existing = current_subscription(institution)
        if existing:
            return existing
        subscription = _open(institution, plan, None, now)
        audit.record(
            AuditLog.Event.SUBSCRIPTION_STARTED,
            None,
            details={"institution_id": institution.pk, "plan": plan.name, "default": True},
        )
    return subscription


def ensure_default_subscriptions(now=None):
    """The sweep: every approved institution is on a plan (a newly approved one within a minute)."""
    from apps.institutions.models import InstitutionProfile, InstitutionStatus

    if default_plan() is None:
        return 0
    without = InstitutionProfile.objects.filter(status=InstitutionStatus.APPROVED).exclude(
        subscriptions__status__in=OPEN
    )
    started = 0
    for institution in without:
        if ensure_default_subscription(institution, now):
            started += 1
    return started


def subscribe(institution, plan, period, user, *, request=None, now=None):
    """Choose a plan when the institution has none (normally every approved institution has one)."""
    now = now or timezone.now()
    if not plan.is_active:
        raise BillingError("That plan is no longer available.")
    with transaction.atomic():
        # Lock the institution's subscriptions so two clicks cannot start two.
        list(Subscription.objects.select_for_update().filter(institution=institution))
        if current_subscription(institution):
            raise BillingError("Your institution already has a plan. Change it instead.")
        subscription = _open(institution, plan, user, now)
        audit.record(
            AuditLog.Event.SUBSCRIPTION_STARTED,
            user,
            request,
            details={"institution_id": institution.pk, "plan": plan.name},
        )
    return subscription


def change_plan(subscription, plan, period, user, *, request=None, now=None):
    """A plan with a higher fee starts at once (the month so far is invoiced, a new month begins); a lower
    one applies from the next month. Choosing the current plan again undoes a change asked for earlier."""
    now = now or timezone.now()
    if not plan.is_active:
        raise BillingError("That plan is no longer available.")
    if subscription.status not in OPEN:
        raise BillingError("This subscription has ended.")
    with transaction.atomic():
        subscription = Subscription.objects.select_for_update().select_related("plan").get(pk=subscription.pk)
        if plan.pk == subscription.plan_id:
            if not subscription.next_plan_id:
                raise BillingError("That is already your plan.")
            subscription.next_plan = None
            subscription.next_billing_period = ""
            subscription.cancel_at_period_end = False
            subscription.save()
            when = "kept"
        elif plan.monthly_price > subscription.price:
            _switch_now(subscription, plan, now)
            when = "now"
        else:
            subscription.next_plan = plan
            subscription.next_billing_period = BillingPeriod.MONTHLY
            subscription.cancel_at_period_end = False
            subscription.save()
            when = "next_period"
        audit.record(
            AuditLog.Event.SUBSCRIPTION_CHANGED,
            user,
            request,
            details={"institution_id": subscription.institution_id, "plan": plan.name, "when": when},
        )
    return subscription


def cancel(subscription, user, *, request=None, now=None):
    """Stop a plan with a monthly fee: the institution moves to the default plan when the month ends."""
    with transaction.atomic():
        subscription = Subscription.objects.select_for_update().get(pk=subscription.pk)
        if subscription.status not in OPEN:
            raise BillingError("This subscription has already ended.")
        target = default_plan()
        if not subscription.price or target is None:
            raise BillingError("This plan has no monthly fee, so there is nothing to cancel.")
        subscription.cancel_at_period_end = True
        subscription.next_plan = target
        subscription.next_billing_period = BillingPeriod.MONTHLY
        subscription.save()
        audit.record(
            AuditLog.Event.SUBSCRIPTION_CANCELLED,
            user,
            request,
            details={"institution_id": subscription.institution_id, "moves_to": target.name},
        )
    return subscription


def resume(subscription, user, *, request=None, now=None):
    """Undo a cancellation before the month ends: the plan carries on."""
    now = now or timezone.now()
    with transaction.atomic():
        subscription = Subscription.objects.select_for_update().get(pk=subscription.pk)
        if subscription.status not in OPEN or subscription.current_period_end <= now:
            raise BillingError("This subscription has already ended.")
        if not subscription.cancel_at_period_end:
            raise BillingError("This subscription is not cancelled.")
        subscription.cancel_at_period_end = False
        subscription.next_plan = None
        subscription.next_billing_period = ""
        subscription.save()
        audit.record(
            AuditLog.Event.SUBSCRIPTION_CHANGED,
            user,
            request,
            details={"institution_id": subscription.institution_id, "resumed": True},
        )
    return subscription


def may_start_session(institution, *, emergency):
    """Whether billing lets this institution's staff start a session now (the rules are in limits.py)."""
    from .limits import BillingBlocked, ensure_may_start

    try:
        ensure_may_start(institution, emergency=emergency)
    except BillingBlocked:
        return False
    return True


# --- closing a month: what was used ---------------------------------------------------------------


def pending_credits(institution, end):
    """Minutes given back to the institution that have not come off a closed month yet."""
    return list(MinuteCredit.objects.filter(institution=institution, usage_window__isnull=True, created_at__lt=end))


def usage_lines(subscription, start, end):
    """The invoice lines for the minutes used between `start` and `end` on this subscription's terms:
    minutes beyond the included ones at the plan's rate (less any minutes credited by SignConnect), and the
    free trial calls and credits listed. Returns (lines, used units, minutes over, credits)."""
    charges = list(
        SessionCharge.objects.filter(
            institution=subscription.institution, ended_at__gte=start, ended_at__lt=end
        ).order_by("ended_at", "id")
    )
    units = sum(c.units for c in charges)
    included = subscription.minutes_per_month
    rate = subscription.rate_per_minute
    credits = pending_credits(subscription.institution, end)
    credited = sum(c.minutes for c in credits)
    extra = max(0, units - included - credited)
    period = f"{_day(start)} to {_day(end)}"
    less = f", less {credited:,} credited" if credited else ""
    lines = []
    if extra:
        if included:
            lines.append(
                (f"Extra minutes, {period}: {units:,} used of {included:,} included{less}", extra, rate)
            )
        else:
            lines.append((f"Minutes used, {period}{less}", extra, rate))
    trial = [c for c in charges if c.trial]
    if trial:
        free = sum(c.free_minutes for c in trial)
        lines.append(
            (
                f"Free trial calls: {len(trial)} call{'s' if len(trial) != 1 else ''}, "
                f"{free:,} minutes not charged",
                1,
                0,
            )
        )
    for credit in credits:
        lines.append((f"Credit: {credit.minutes:,} minutes ({credit.reason})", 1, 0))
    return lines, units, extra, credits


def _close(subscription, start, end):
    """Record a closed month once. Returns its usage lines (an empty list if it was closed already)."""
    if end <= start or UsageWindowClose.objects.filter(subscription=subscription, window_start=start).exists():
        return []
    lines, units, extra, credits = usage_lines(subscription, start, end)
    closed = UsageWindowClose.objects.create(
        subscription=subscription,
        window_start=start,
        window_end=end,
        plan_minutes=subscription.minutes_per_month,
        used=units,
        overage=extra,
    )
    MinuteCredit.objects.filter(pk__in=[c.pk for c in credits]).update(usage_window=closed)
    return lines


def credit_minutes(institution, minutes, reason, user, *, request=None):
    """A SignConnect administrator gives an institution minutes back (e.g. a failed call). They come off the
    minutes charged when the month closes."""
    reason = (reason or "").strip()
    if minutes < 1:
        raise BillingError("Give at least 1 minute.")
    if not reason:
        raise BillingError("Say why, for example the failed call's date.")
    credit = MinuteCredit.objects.create(institution=institution, minutes=minutes, reason=reason[:200],
                                         created_by=user)
    audit.record(
        AuditLog.Event.MINUTES_CREDITED,
        user,
        request,
        details={"institution": institution.pk, "minutes": minutes, "reason": credit.reason},
    )
    return credit


def _issue_month_invoice(subscription, lines, *, period, now):
    """Issue the invoice for a month's usage and/or the next month's fee, unless nothing is owed."""
    if not any(quantity * unit for _, quantity, unit in lines):
        return None
    has_fee = any(description.startswith(f"{subscription.plan.name} plan,") for description, _, _ in lines)
    invoice = issue_invoice(
        subscription.institution,
        lines,
        subscription=subscription,
        period=period,
        now=now,
        kind=Invoice.Kind.PLAN if has_fee else Invoice.Kind.OVERAGE,
    )
    UsageWindowClose.objects.filter(subscription=subscription, invoice__isnull=True, window_end=period[0]).update(
        invoice=invoice
    )
    return invoice


def _switch_now(subscription, plan, now):
    """An upgrade: invoice the month so far on the old terms, then start a new month on `plan`."""
    old_start = subscription.current_period_start
    lines = _close(subscription, old_start, now)
    _copy_plan(subscription, plan)
    subscription.current_period_start = now
    subscription.current_period_end = add_months(now, 1)
    subscription.next_plan = None
    subscription.next_billing_period = ""
    subscription.cancel_at_period_end = False
    subscription.save()
    if plan.monthly_price:
        lines = lines + [
            (fee_line(plan.name, plan.minutes_per_month, plan.rate_per_minute, now, subscription.current_period_end),
             1, plan.monthly_price)
        ]
    _issue_month_invoice(subscription, lines, period=(now, subscription.current_period_end), now=now)


def _roll_over(subscription, now):
    """The month has ended: invoice its usage and the next month's fee, and start the next month."""
    start, end = subscription.current_period_start, subscription.current_period_end
    lines = _close(subscription, start, end)
    if subscription.next_plan_id:
        _copy_plan(subscription, subscription.next_plan)
    subscription.next_plan = None
    subscription.next_billing_period = ""
    subscription.cancel_at_period_end = False
    subscription.billing_period = BillingPeriod.MONTHLY
    subscription.current_period_start = end
    subscription.current_period_end = add_months(end, 1)
    subscription.save()
    if subscription.price:
        lines = lines + [
            (
                fee_line(
                    subscription.plan.name,
                    subscription.minutes_per_month,
                    subscription.rate_per_minute,
                    end,
                    subscription.current_period_end,
                ),
                1,
                subscription.price,
            )
        ]
    _issue_month_invoice(subscription, lines, period=(end, subscription.current_period_end), now=now)


# --- invoices ------------------------------------------------------------------------------------


def _next_number(now):
    year = timezone.localtime(now).year
    counter, _ = InvoiceCounter.objects.select_for_update().get_or_create(year=year)
    counter.last += 1
    counter.save(update_fields=["last"])
    return f"SC-INV-{year}-{counter.last:04d}"


def issue_invoice(institution, lines, *, subscription=None, period=(None, None), now=None, kind=Invoice.Kind.PLAN):
    """Issue an invoice. `lines` are (description, quantity, unit_price) in whole UGX. No VAT is charged."""
    now = now or timezone.now()
    with transaction.atomic():
        subtotal = sum(quantity * unit_price for _, quantity, unit_price in lines)
        invoice = Invoice.objects.create(
            number=_next_number(now),
            kind=kind,
            institution=institution,
            subscription=subscription,
            period_start=period[0],
            period_end=period[1],
            issued_at=now,
            due_date=timezone.localdate(now) + timedelta(days=settings.BILLING_PAYMENT_TERMS_DAYS),
            subtotal=subtotal,
            vat_percent=0,
            vat_amount=0,
            total=subtotal,
            **_bill_to(institution),
        )
        InvoiceLine.objects.bulk_create(
            InvoiceLine(invoice=invoice, description=d, quantity=q, unit_price=p, amount=q * p) for d, q, p in lines
        )
        audit.record(
            AuditLog.Event.INVOICE_ISSUED,
            None,
            details={"invoice": invoice.number, "institution_id": institution.pk, "total": invoice.total},
        )
    # A one-off booking's invoice goes out in the one email that also carries the new account's sign-in
    # (one_off.accept), so the organisation never gets an invoice email without the password.
    if kind != Invoice.Kind.ONE_OFF:
        transaction.on_commit(lambda: _tell_invoice_issued(invoice))
    return invoice


def _tell_invoice_issued(invoice):
    body = (
        f"Hello,\n\nInvoice {invoice.number} for {invoice.bill_to_name} is ready: {ugx(invoice.total)}, "
        f"due by {invoice.due_date:%d %b %Y}.\n\n"
        "Please pay by bank transfer or Airtel Money and quote the invoice number as the payment reference. "
        "The payment details are on the invoice, which you can download from Billing in SignConnect.\n"
    )
    _tell_institution(invoice.institution, f"SignConnect invoice {invoice.number}", body, button_label="View invoice")


def payment_text(invoice):
    """How an invoice was paid, in words (the receipt and the PDF)."""
    how = "by Airtel Money to our merchant account" if invoice.paid_to == MoneyAccount.AIRTEL else "by bank transfer"
    text = f"{ugx(invoice.amount_received)} {how} (reference {invoice.paid_reference})"
    if invoice.wht_amount:
        certificate = (
            f"certificate {invoice.wht_certificate}" if invoice.wht_certificate else "certificate still to come"
        )
        text += f" + {ugx(invoice.wht_amount)} withholding tax ({certificate})"
    return text


def mark_paid(invoice, reference, user, *, amount_received=None, wht_amount=0, wht_certificate="",
              paid_on=None, paid_to=MoneyAccount.BANK, request=None, now=None):
    """The payment is in: by bank transfer (or to the Airtel merchant account, `paid_to`), plus any withholding
    tax the institution deducted (paid to URA for SignConnect). Together they must make the invoice's total.
    The WHT certificate can come later. `paid_on`: the day the money arrived (default today; payments are
    often recorded a day or two later). The money is recorded in the account it arrived in (money.py)."""
    from . import money

    now = now or timezone.now()
    if paid_on is not None:
        today = timezone.localdate(now)
        if paid_on > today:
            raise BillingError("The payment date cannot be in the future.")
        if paid_on < timezone.localdate(invoice.issued_at):
            raise BillingError("The payment date cannot be before the invoice was issued.")
        if paid_on != today:
            now = timezone.make_aware(datetime.combine(paid_on, time(12, 0)))
    reference = (reference or "").strip()
    wht_certificate = (wht_certificate or "").strip()
    if not reference:
        raise BillingError("Enter the bank reference of the payment.")
    with transaction.atomic():
        invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
        if invoice.status not in UNPAID:
            raise BillingError(f"This invoice is {invoice.get_status_display().lower()}.")
        wht_amount = int(wht_amount or 0)
        received = invoice.total - wht_amount if amount_received is None else int(amount_received)
        if wht_amount < 0 or received < 0 or received + wht_amount != invoice.total:
            raise BillingError(
                f"The bank payment and the withholding tax must add up to the invoice total, {ugx(invoice.total)}."
            )
        invoice.status = Invoice.Status.PAID
        invoice.paid_at = now
        invoice.paid_reference = reference
        invoice.paid_to = paid_to
        invoice.amount_received = received
        invoice.wht_amount = wht_amount
        invoice.wht_certificate = wht_certificate if wht_amount else ""
        invoice.marked_paid_by = user
        invoice.save()
        money.invoice_paid(invoice, user)
        subscription = invoice.subscription
        if (
            subscription
            and subscription.status == Status.PAST_DUE
            and not subscription.invoices.filter(status=Invoice.Status.OVERDUE).exists()
        ):
            subscription.status = Status.ACTIVE
            subscription.save(update_fields=["status"])
        audit.record(
            AuditLog.Event.INVOICE_PAID,
            user,
            request,
            details={
                "invoice": invoice.number,
                "reference": reference,
                "total": invoice.total,
                "received": received,
                "wht": wht_amount,
                "paid_to": paid_to,
            },
        )
    more = ""
    if invoice.wht_amount and not invoice.wht_certificate:
        more = (
            f"\n\nPlease send us the withholding tax certificate for {ugx(invoice.wht_amount)} when you have "
            f"it, quoting {invoice.number}."
        )
    body = (
        f"Hello,\n\nThank you: invoice {invoice.number} ({ugx(invoice.total)}) is paid: {payment_text(invoice)}."
        f"{more}\n\nThis email is your receipt.\n"
    )
    subject = f"Payment received for {invoice.number}"
    if invoice.kind != Invoice.Kind.ONE_OFF:  # a one-off booking's receipt comes with its link (one_off.py)
        transaction.on_commit(lambda: _tell_institution(invoice.institution, subject, body))
    from .one_off import invoice_paid as one_off_paid

    one_off_paid(invoice, now=now)  # a one-off booking's invoice: book the session (Card G)
    return invoice


def record_wht_certificate(invoice, certificate, user, *, request=None):
    """Add (or correct) the WHT certificate number of a paid invoice, once it arrives."""
    certificate = (certificate or "").strip()
    if not certificate:
        raise BillingError("Enter the WHT certificate number.")
    if invoice.status != Invoice.Status.PAID or not invoice.wht_amount:
        raise BillingError("Only a paid invoice with withholding tax has a WHT certificate.")
    invoice.wht_certificate = certificate
    invoice.save(update_fields=["wht_certificate"])
    audit.record(
        AuditLog.Event.INVOICE_WHT_CERTIFICATE,
        user,
        request,
        details={"invoice": invoice.number, "certificate": certificate},
    )
    return invoice


def record_fdn(invoice, fdn, user, *, request=None):
    fdn = (fdn or "").strip()
    if not fdn:
        raise BillingError("Enter the EFRIS Fiscal Document Number.")
    if invoice.status == Invoice.Status.CANCELLED:
        raise BillingError("This invoice is cancelled.")
    invoice.efris_fdn = fdn
    invoice.save(update_fields=["efris_fdn"])
    audit.record(AuditLog.Event.INVOICE_FDN_RECORDED, user, request, details={"invoice": invoice.number, "fdn": fdn})
    return invoice


def _cancel_invoice(invoice, reason, user, *, request=None, now=None):
    invoice.status = Invoice.Status.CANCELLED
    invoice.cancelled_at = now or timezone.now()
    invoice.cancel_reason = reason
    invoice.save(update_fields=["status", "cancelled_at", "cancel_reason"])
    audit.record(
        AuditLog.Event.INVOICE_CANCELLED, user, request, details={"invoice": invoice.number, "reason": reason}
    )


def cancel_invoice(invoice, reason, user, *, request=None, now=None):
    reason = (reason or "").strip()
    if not reason:
        raise BillingError("Give a reason for cancelling the invoice.")
    with transaction.atomic():
        invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
        if invoice.status not in UNPAID:
            raise BillingError(f"This invoice is {invoice.get_status_display().lower()}.")
        _cancel_invoice(invoice, reason, user, request=request, now=now)
    return invoice


# --- the sweep (every minute, from dispatch_requests) --------------------------------------------


def sweep(now=None):
    """Keep billing up to date. Safe to repeat: everything happens once.

    1. Every approved institution is on a plan (the default plan for a newly approved one).
    2. Months that have ended: one invoice (usage + the next month's fee) and the next month starts.
    3. Unpaid invoices past their due date become overdue (the institution is told).
    4. Reminders and pauses (limits.py): the plan renews in a week; an invoice so overdue that normal
       calls are paused.
    """
    from .limits import alert_long_overdue, renewal_reminders

    now = now or timezone.now()
    counts = {"plans_started": ensure_default_subscriptions(now), "months_closed": 0, "overdue": 0}

    ended = Subscription.objects.filter(status__in=OPEN, current_period_end__lte=now)
    for pk in ended.values_list("pk", flat=True):
        with transaction.atomic():
            sub = (
                Subscription.objects.select_for_update(of=("self",))
                .select_related("plan", "next_plan", "institution")
                .get(pk=pk)
            )
            if sub.current_period_end > now or sub.status not in OPEN:
                continue
            if sub.status == Status.TRIAL:  # made before pricing v2: carries on as active
                sub.status = Status.ACTIVE
            _roll_over(sub, now)
            counts["months_closed"] += 1

    today = timezone.localdate(now)
    for pk in Invoice.objects.filter(status=Invoice.Status.ISSUED, due_date__lt=today).values_list("pk", flat=True):
        with transaction.atomic():
            # of=self: Postgres cannot lock the optional (outer-joined) subscription row.
            invoice = (
                Invoice.objects.select_for_update(of=("self",))
                .select_related("institution", "subscription")
                .get(pk=pk)
            )
            if invoice.status != Invoice.Status.ISSUED:
                continue
            invoice.status = Invoice.Status.OVERDUE
            invoice.save(update_fields=["status"])
            sub = invoice.subscription
            if sub and sub.status == Status.ACTIVE:
                sub.status = Status.PAST_DUE
                sub.save(update_fields=["status"])
            body = (
                f"Hello,\n\nInvoice {invoice.number} ({ugx(invoice.total)}) was due on "
                f"{invoice.due_date:%d %b %Y} and has not been paid yet.\n\n"
                "Please pay by bank transfer or Airtel Money, quoting the invoice number. The video call for your "
                "booking opens only once it is paid. If you have already paid, you can ignore this email.\n"
            ) if invoice.kind == Invoice.Kind.ONE_OFF else (
                f"Hello,\n\nInvoice {invoice.number} ({ugx(invoice.total)}) was due on "
                f"{invoice.due_date:%d %b %Y} and has not been paid yet.\n\n"
                "Please pay by bank transfer, quoting the invoice number. If it is still unpaid "
                f"{settings.BILLING_OVERDUE_GRACE_DAYS} days after the due date, normal calls are paused until "
                "it is paid. If you have already paid, you can ignore this email.\n"
            )
            transaction.on_commit(
                lambda inst=invoice.institution, b=body, n=invoice.number: _tell_institution(
                    inst, f"Invoice {n} is overdue", b
                )
            )
            counts["overdue"] += 1

    counts["calls_paused"] = alert_long_overdue(now)
    counts["renewal_reminders"] = renewal_reminders(now)
    return counts


def start_of_day(day):
    """The first moment of a local date."""
    return timezone.make_aware(datetime.combine(day, time.min))


def charges_between(institution, start, end):
    """The session charges counted between two moments (for usage)."""
    return SessionCharge.objects.filter(institution=institution, ended_at__gte=start, ended_at__lt=end)


def units_between(institution, start, end):
    return charges_between(institution, start, end).aggregate(total=Sum("units"))["total"] or 0


def trial_calls_used(institution):
    return SessionCharge.objects.filter(institution=institution, trial=True).aggregate(n=Count("id"))["n"] or 0
