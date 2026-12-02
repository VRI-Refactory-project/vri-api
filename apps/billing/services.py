"""The billing rules: subscribing, trials, plan changes, cancelling, invoices and the daily sweep.

- An institution's first subscription starts with a free trial (BILLING_TRIAL_DAYS), once only.
  Cancelling during the trial ends it at once and nothing is owed (the money-back guarantee).
- When the trial ends the subscription becomes active and the first invoice is issued.
- Renewal invoices go out BILLING_RENEWAL_NOTICE_DAYS before a period ends. Invoices are due
  BILLING_PAYMENT_TERMS_DAYS after they are issued; unpaid ones then become overdue.
- Cancelling after the trial stops the renewal; the service runs to the end of the period.
- A plan change during the trial applies at once, later from the next period.

Billing never stands in the way of an emergency: see may_start_session (used once usage is counted).
"""

import calendar
import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.audit import services as audit
from apps.audit.models import AuditLog
from apps.core.emailing import branded_html, send_branded_email
from apps.notifications.services import create_notification

from .models import BillingDetails, BillingPeriod, Invoice, InvoiceCounter, InvoiceLine, Plan, Subscription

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


def period_end(start, period):
    return add_months(start, 12 if period == BillingPeriod.ANNUAL else 1)


def vat_for(subtotal, percent=None):
    """VAT in whole UGX, rounded half up."""
    percent = settings.BILLING_VAT_PERCENT if percent is None else percent
    return (subtotal * percent + 50) // 100


def _day(moment):
    return timezone.localtime(moment).strftime("%d %b %Y").lstrip("0")


def ugx(amount):
    return f"UGX {amount:,}"


# --- who is billed -------------------------------------------------------------------------------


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


def _admins(institution):
    from apps.institutions.models import InstitutionStaff, StaffRole

    return [
        m.user
        for m in InstitutionStaff.objects.select_related("user").filter(
            institution=institution, role=StaffRole.ADMIN, is_active=True, revoked_at__isnull=True
        )
    ]


def _billing_page():
    return f"{settings.FRONTEND_URL.rstrip('/')}/dashboard/institution/billing"


def _tell_institution(institution, subject, body, *, button_label="Open Billing"):
    """Email the institution's billing contact and notify its administrators in the app.

    Billing must keep going when email is down, so a failed email is only logged.
    """
    paragraphs = [part.strip() for part in body.split("\n\n") if part.strip()]
    summary = paragraphs[1] if len(paragraphs) > 1 else paragraphs[0]  # skip the "Hello," line
    for user in _admins(institution):
        create_notification(user=user, title=subject, body=summary, data={"screen": "billing"})
    to = billing_email(institution)
    if not to:
        return
    try:
        html = branded_html(body, icon="invoice", button=(button_label, _billing_page()))
        send_branded_email(subject, body, html, to, institution.organisation_name, log=logger)
    except Exception:  # email down, bad address, ...
        logger.exception("billing_email_failed institution=%s subject=%s", institution.pk, subject)


# --- subscriptions -------------------------------------------------------------------------------


def current_subscription(institution):
    """The institution's open subscription, or None."""
    return (
        Subscription.objects.select_related("plan", "next_plan")
        .filter(institution=institution, status__in=OPEN)
        .first()
    )


def has_had_trial(institution):
    return Subscription.objects.filter(institution=institution, trial_ends_at__isnull=False).exists()


def subscribe(institution, plan, period, user, *, request=None, now=None):
    """Start a subscription: a free trial if the institution never had one, otherwise invoiced at once."""
    now = now or timezone.now()
    if period not in BillingPeriod.values:
        raise BillingError("Choose monthly or annual billing.")
    with transaction.atomic():
        # Lock the institution's subscriptions so two clicks cannot start two.
        list(Subscription.objects.select_for_update().filter(institution=institution))
        if current_subscription(institution):
            raise BillingError("Your institution already has a subscription. Change its plan instead.")
        if not plan.is_active:
            raise BillingError("That plan is no longer available.")
        trial = not has_had_trial(institution)
        start = now
        end = now + timedelta(days=settings.BILLING_TRIAL_DAYS) if trial else period_end(now, period)
        subscription = Subscription.objects.create(
            institution=institution,
            plan=plan,
            billing_period=period,
            status=Status.TRIAL if trial else Status.ACTIVE,
            minutes_per_month=plan.minutes_per_month,
            price=plan.price_for(period),
            trial_ends_at=end if trial else None,
            current_period_start=start,
            current_period_end=end,
            started_by=user,
        )
        audit.record(
            AuditLog.Event.SUBSCRIPTION_STARTED,
            user,
            request,
            details={"institution_id": institution.pk, "plan": plan.name, "period": period, "trial": trial},
        )
        if not trial:
            issue_period_invoice(subscription, start, end, now=now)
    return subscription


def change_plan(subscription, plan, period, user, *, request=None, now=None):
    """During the trial the change applies at once; later it applies from the next period."""
    now = now or timezone.now()
    if period not in BillingPeriod.values:
        raise BillingError("Choose monthly or annual billing.")
    if not plan.is_active:
        raise BillingError("That plan is no longer available.")
    if subscription.status not in OPEN:
        raise BillingError("This subscription has ended.")
    with transaction.atomic():
        subscription = Subscription.objects.select_for_update().get(pk=subscription.pk)
        if subscription.status == Status.TRIAL:
            subscription.plan = plan
            subscription.billing_period = period
            subscription.minutes_per_month = plan.minutes_per_month
            subscription.price = plan.price_for(period)
            subscription.next_plan = None
            subscription.next_billing_period = ""
            when = "now"
        else:
            subscription.next_plan = plan
            subscription.next_billing_period = period
            when = "next_period"
        subscription.cancel_at_period_end = False
        subscription.save()
        audit.record(
            AuditLog.Event.SUBSCRIPTION_CHANGED,
            user,
            request,
            details={"institution_id": subscription.institution_id, "plan": plan.name, "period": period, "when": when},
        )
    return subscription


def cancel(subscription, user, *, request=None, now=None):
    """During the trial: ends at once, nothing owed. Later: no renewal; service runs to the period's end."""
    now = now or timezone.now()
    with transaction.atomic():
        subscription = Subscription.objects.select_for_update().get(pk=subscription.pk)
        if subscription.status not in OPEN:
            raise BillingError("This subscription has already ended.")
        in_trial = subscription.status == Status.TRIAL
        if in_trial:
            subscription.status = Status.CANCELLED
            subscription.cancelled_at = now
            subscription.current_period_end = now
        else:
            subscription.cancel_at_period_end = True
            subscription.next_plan = None
            subscription.next_billing_period = ""
            # A renewal invoice already issued for the period that will not happen is withdrawn.
            for invoice in subscription.invoices.filter(
                status__in=UNPAID, period_start__gte=subscription.current_period_end
            ):
                _cancel_invoice(invoice, "The subscription was cancelled before this period.", user, now=now)
        subscription.save()
        audit.record(
            AuditLog.Event.SUBSCRIPTION_CANCELLED,
            user,
            request,
            details={"institution_id": subscription.institution_id, "during_trial": in_trial},
        )
    return subscription


def resume(subscription, user, *, request=None, now=None):
    """Undo a cancellation before the period ends: the subscription renews again as normal.

    A renewal invoice withdrawn by the cancellation is issued again by the next sweep.
    """
    now = now or timezone.now()
    with transaction.atomic():
        subscription = Subscription.objects.select_for_update().get(pk=subscription.pk)
        if subscription.status not in (Status.ACTIVE, Status.PAST_DUE) or subscription.current_period_end <= now:
            raise BillingError("This subscription has already ended.")
        if not subscription.cancel_at_period_end:
            raise BillingError("This subscription is not cancelled.")
        subscription.cancel_at_period_end = False
        subscription.save()
        audit.record(
            AuditLog.Event.SUBSCRIPTION_CHANGED,
            user,
            request,
            details={"institution_id": subscription.institution_id, "resumed": True},
        )
    return subscription


def may_start_session(institution, *, emergency):
    """Whether billing lets this institution's staff start a session. An emergency always may.

    The rules (batch 3) are in limits.py; this answers yes or no.
    """
    if emergency:
        return True  # never refused because of billing
    from .limits import access_problem

    return access_problem(institution) is None


# --- invoices ------------------------------------------------------------------------------------


def _next_number(now):
    year = timezone.localtime(now).year
    counter, _ = InvoiceCounter.objects.select_for_update().get_or_create(year=year)
    counter.last += 1
    counter.save(update_fields=["last"])
    return f"SC-INV-{year}-{counter.last:04d}"


def issue_invoice(institution, lines, *, subscription=None, period=(None, None), now=None, kind=Invoice.Kind.PLAN):
    """Issue an invoice. `lines` are (description, quantity, unit_price) in whole UGX, VAT-exclusive."""
    now = now or timezone.now()
    with transaction.atomic():
        subtotal = sum(quantity * unit_price for _, quantity, unit_price in lines)
        percent = settings.BILLING_VAT_PERCENT
        vat = vat_for(subtotal, percent)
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
            vat_percent=percent,
            vat_amount=vat,
            total=subtotal + vat,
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
    transaction.on_commit(lambda: _tell_invoice_issued(invoice))
    return invoice


def period_line(plan_name, period, minutes, start, end):
    label = "annual" if period == BillingPeriod.ANNUAL else "monthly"
    return f"{plan_name} plan ({label}), {_day(start)} to {_day(end)}: {minutes:,} minutes per month"


def issue_period_invoice(subscription, start, end, *, plan=None, period=None, now=None, notes=()):
    """The invoice for one billing period. `notes` are information lines at UGX 0 (e.g. minutes used)."""
    plan = plan or subscription.plan
    period = period or subscription.billing_period
    price = plan.price_for(period)
    return issue_invoice(
        subscription.institution,
        [(period_line(plan.name, period, plan.minutes_per_month, start, end), 1, price)]
        + [(note, 1, 0) for note in notes],
        subscription=subscription,
        period=(start, end),
        now=now,
    )


def _tell_invoice_issued(invoice):
    body = (
        f"Hello,\n\nInvoice {invoice.number} for {invoice.bill_to_name} is ready: {ugx(invoice.total)} "
        f"including VAT, due by {invoice.due_date:%d %b %Y}.\n\n"
        "Please pay by bank transfer and quote the invoice number as the payment reference. The bank "
        "details are on the invoice, which you can download from Billing in SignConnect.\n"
    )
    _tell_institution(invoice.institution, f"SignConnect invoice {invoice.number}", body, button_label="View invoice")


def mark_paid(invoice, reference, user, *, request=None, now=None):
    now = now or timezone.now()
    reference = (reference or "").strip()
    if not reference:
        raise BillingError("Enter the bank reference of the payment.")
    with transaction.atomic():
        invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
        if invoice.status not in UNPAID:
            raise BillingError(f"This invoice is {invoice.get_status_display().lower()}.")
        invoice.status = Invoice.Status.PAID
        invoice.paid_at = now
        invoice.paid_reference = reference
        invoice.marked_paid_by = user
        invoice.save()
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
            details={"invoice": invoice.number, "reference": reference, "total": invoice.total},
        )
    body = (
        f"Hello,\n\nThank you: we have received {ugx(invoice.total)} for invoice {invoice.number} "
        f"(bank reference {reference}).\n\nThis email is your receipt.\n"
    )
    subject = f"Payment received for {invoice.number}"
    transaction.on_commit(lambda: _tell_institution(invoice.institution, subject, body))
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


def _start_next_period(subscription, now):
    """Roll a subscription into its next period, applying a plan change asked for earlier."""
    if subscription.next_plan_id:
        plan, period = subscription.next_plan, subscription.next_billing_period
        subscription.plan = plan
        subscription.billing_period = period
        subscription.minutes_per_month = plan.minutes_per_month
        subscription.price = plan.price_for(period)
        subscription.next_plan = None
        subscription.next_billing_period = ""
    start = subscription.current_period_end
    subscription.current_period_start = start
    subscription.current_period_end = period_end(start, subscription.billing_period)


def sweep(now=None):
    """End trials, issue renewal invoices, roll periods over, mark unpaid invoices overdue. Safe to repeat."""
    now = now or timezone.now()
    counts = {"trials_ended": 0, "renewals_issued": 0, "periods_started": 0, "ended": 0, "overdue": 0}

    # 1. Trials that have run out: active, and the first invoice.
    for pk in Subscription.objects.filter(status=Status.TRIAL, trial_ends_at__lte=now).values_list("pk", flat=True):
        with transaction.atomic():
            sub = Subscription.objects.select_for_update(of=("self",)).select_related("plan", "institution").get(pk=pk)
            if sub.status != Status.TRIAL:
                continue
            if sub.cancel_at_period_end:
                sub.status, sub.cancelled_at = Status.CANCELLED, now
                sub.save()
                counts["ended"] += 1
                continue
            _start_next_period(sub, now)
            sub.status = Status.ACTIVE
            sub.save()
            issue_period_invoice(sub, sub.current_period_start, sub.current_period_end, now=now)
            counts["trials_ended"] += 1

    # 2. Renewal invoices, a few days before the period ends (once per period).
    notice = timedelta(days=settings.BILLING_RENEWAL_NOTICE_DAYS)
    due_soon = Subscription.objects.filter(
        status__in=(Status.ACTIVE, Status.PAST_DUE), cancel_at_period_end=False, current_period_end__lte=now + notice
    )
    for pk in due_soon.values_list("pk", flat=True):
        with transaction.atomic():
            sub = Subscription.objects.select_for_update(of=("self",)).select_related("plan", "next_plan").get(pk=pk)
            start = sub.current_period_end
            if sub.cancel_at_period_end or sub.invoices.filter(period_start=start).exclude(
                status=Invoice.Status.CANCELLED
            ).exists():
                continue
            plan = sub.next_plan or sub.plan
            period = sub.next_billing_period or sub.billing_period
            from .charging import usage_line  # charging builds on this module

            issue_period_invoice(
                sub, start, period_end(start, period), plan=plan, period=period, now=now,
                notes=[usage_line(sub, now)],
            )
            counts["renewals_issued"] += 1

    # 2b. Months that have ended: top-up minutes used and overage worked out, overage invoiced (batch 3).
    #     Before the periods roll over, so the last month of a period is closed on the right plan.
    from .limits import alert_long_overdue, close_finished_windows

    counts["months_closed"] = close_finished_windows(now)

    # 3. Periods that have ended: the next one starts, or the subscription ends if it was cancelled.
    ended = Subscription.objects.filter(status__in=(Status.ACTIVE, Status.PAST_DUE), current_period_end__lte=now)
    for pk in ended.values_list("pk", flat=True):
        with transaction.atomic():
            sub = Subscription.objects.select_for_update(of=("self",)).select_related("next_plan").get(pk=pk)
            if sub.current_period_end > now or sub.status not in (Status.ACTIVE, Status.PAST_DUE):
                continue
            if sub.cancel_at_period_end:
                sub.status, sub.cancelled_at = Status.CANCELLED, now
                counts["ended"] += 1
            else:
                _start_next_period(sub, now)
                counts["periods_started"] += 1
            sub.save()

    # 4. Unpaid invoices past their due date.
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
                "Please pay by bank transfer, quoting the invoice number. Emergency sessions always stay "
                "available. If you have already paid, you can ignore this email.\n"
            )
            transaction.on_commit(
                lambda inst=invoice.institution, b=body, n=invoice.number: _tell_institution(
                    inst, f"Invoice {n} is overdue", b
                )
            )
            counts["overdue"] += 1

    # 5. Invoices so overdue that only emergencies work now: tell the institution, once per invoice.
    counts["overdue_limited"] = alert_long_overdue(now)
    return counts


def active_plans():
    return Plan.objects.filter(is_active=True)
