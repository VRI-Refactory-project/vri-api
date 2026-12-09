"""The Overview tab (SignConnect administrators): every institution's month at a glance, revenue by month, and
the minutes given back to institutions."""

from datetime import date

from django.db.models import Max, Sum
from django.utils import timezone

from .limits import access_problem
from .models import Invoice, MinuteCredit, SessionCharge
from .services import UNPAID, current_subscription, pending_credits


def institutions(now=None):
    """One row per approved institution: plan, minutes this month, what it owes, whether calls are paused."""
    from apps.institutions.models import InstitutionProfile

    now = now or timezone.now()
    rows = []
    for institution in InstitutionProfile.objects.filter(status="APPROVED").order_by("organisation_name"):
        subscription = current_subscription(institution)
        used = included = credited = 0
        if subscription is not None:
            start, end = subscription.current_period_start, subscription.current_period_end
            used = (
                SessionCharge.objects.filter(institution=institution, ended_at__gte=start, ended_at__lt=end)
                .aggregate(total=Sum("units"))["total"]
                or 0
            )
            included = subscription.minutes_per_month
            credited = sum(c.minutes for c in pending_credits(institution, end))
        invoices = Invoice.objects.filter(institution=institution)
        unpaid = invoices.filter(status__in=UNPAID)
        problem = access_problem(institution, now)
        rows.append(
            {
                "id": institution.pk,
                "name": institution.organisation_name,
                "plan": subscription.plan.name if subscription else "",
                "used": used,
                "included": included,
                "credited": credited,
                "extra": max(0, used - included - credited),
                "owed": unpaid.aggregate(total=Sum("total"))["total"] or 0,
                "unpaid_count": unpaid.count(),
                "overdue": invoices.filter(status=Invoice.Status.OVERDUE).exists(),
                "paused": bool(problem),
                "last_paid": invoices.aggregate(last=Max("paid_at"))["last"],
            }
        )
    return rows


def _month_starts(today, months):
    starts = []
    year, month = today.year, today.month
    for _ in range(months):
        starts.append(date(year, month, 1))
        year, month = (year, month - 1) if month > 1 else (year - 1, 12)
    return list(reversed(starts))


def revenue(now=None, months=6):
    """The last `months` calendar months: invoiced to institutions, paid by them (bank or Airtel plus the
    withholding tax), and what Deaf users paid for their calls."""
    now = now or timezone.now()
    tz = timezone.get_current_timezone()
    starts = _month_starts(timezone.localdate(now), months)
    rows = []
    for index, start in enumerate(starts):
        end = starts[index + 1] if index + 1 < len(starts) else None
        begin = timezone.make_aware(timezone.datetime.combine(start, timezone.datetime.min.time()), tz)
        finish = (
            timezone.make_aware(timezone.datetime.combine(end, timezone.datetime.min.time()), tz) if end else None
        )

        def within(field, qs):
            qs = qs.filter(**{f"{field}__gte": begin})
            return qs.filter(**{f"{field}__lt": finish}) if finish else qs

        invoiced = within("issued_at", Invoice.objects.exclude(status=Invoice.Status.CANCELLED))
        paid = within("paid_at", Invoice.objects.filter(status=Invoice.Status.PAID)).aggregate(
            received=Sum("amount_received"), wht=Sum("wht_amount")
        )
        deaf = within("ended_at", SessionCharge.objects.filter(payer=SessionCharge.Payer.DEAF_USER))
        rows.append(
            {
                "month": start,
                "invoiced": invoiced.aggregate(total=Sum("total"))["total"] or 0,
                "paid": (paid["received"] or 0) + (paid["wht"] or 0),
                "deaf_calls": deaf.aggregate(total=Sum("amount_due"))["total"] or 0,
            }
        )
    return rows


def recent_credits(limit=20):
    return [
        {
            "id": credit.pk,
            "institution": credit.institution.organisation_name,
            "minutes": credit.minutes,
            "reason": credit.reason,
            "by": credit.created_by.full_name if credit.created_by else "",
            "created_at": credit.created_at,
            "applied": credit.usage_window_id is not None,
        }
        for credit in MinuteCredit.objects.select_related("institution", "created_by")[:limit]
    ]
