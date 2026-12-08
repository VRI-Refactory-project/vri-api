"""Pricing v2: the client's package pricing (Communication_Package_Pricing.xlsx).

- The three plans take the package figures (VAT-exclusive, whole UGX). Starter is the default plan: every
  approved institution is on it unless it chooses another. Administrators can change them on the Billing
  page afterwards. Standard and Premium are marked "proposed" in the spreadsheet.
- Billing is monthly only.
- Subscriptions made before pricing v2 carry on: one still in the old 7-day trial moves to Starter (it
  gets the 5 free trial calls instead), the others keep their plan with its new figures.
- Every approved institution without a plan is put on Starter.
- Sessions recorded before pricing v2 count their minutes as they were (one interpreter, no trial).
"""

import calendar

from django.db import migrations
from django.db.models import F
from django.utils import timezone

PLANS = [
    # name, fee/month, minutes included, price per minute, default, features, description
    (
        "Starter",
        0,
        0,
        400,
        True,
        ["Pay as you go: no monthly fee", "Standard interpreter booking", "Support in business hours"],
        "Pay only for the minutes you use.",
    ),
    (
        "Standard",
        55_000,
        150,
        350,
        False,
        ["150 minutes included every month", "Standard interpreter booking", "Support in business hours"],
        "For regular use.",
    ),
    (
        "Premium",
        150_000,
        500,
        300,
        False,
        ["500 minutes included every month", "Priority interpreter booking", "Support 24/7"],
        "For daily use.",
    ),
]


def add_months(moment, months):
    local = timezone.localtime(moment)
    index = local.month - 1 + months
    year, month = local.year + index // 12, index % 12 + 1
    return local.replace(year=year, month=month, day=min(local.day, calendar.monthrange(year, month)[1]))


def forwards(apps, schema_editor):
    Plan = apps.get_model("billing", "Plan")
    Subscription = apps.get_model("billing", "Subscription")
    SessionCharge = apps.get_model("billing", "SessionCharge")
    InstitutionProfile = apps.get_model("institutions", "InstitutionProfile")
    now = timezone.now()

    SessionCharge.objects.filter(units=0, institution__isnull=False).update(units=F("minutes"), plan_rate=F("interpreter_rate"))

    Plan.objects.update(is_default=False)
    plans = {}
    for order, (name, fee, minutes, rate, default, features, description) in enumerate(PLANS):
        plan, _ = Plan.objects.get_or_create(name=name, defaults={"minutes_per_month": minutes, "monthly_price": fee})
        plan.monthly_price = fee
        plan.annual_price = 0
        plan.minutes_per_month = minutes
        plan.rate_per_minute = rate
        plan.is_default = default
        plan.features = features
        plan.description = description
        plan.is_active = True
        plan.sort_order = order
        plan.save()
        plans[name] = plan
    starter = plans["Starter"]

    def copy(subscription, plan):
        subscription.plan = plan
        subscription.billing_period = "monthly"
        subscription.minutes_per_month = plan.minutes_per_month
        subscription.price = plan.monthly_price
        subscription.rate_per_minute = plan.rate_per_minute

    open_statuses = ("trial", "active", "past_due")
    for subscription in Subscription.objects.filter(status__in=open_statuses).select_related("plan"):
        if subscription.status == "trial":
            copy(subscription, starter)
            subscription.status = "active"
            subscription.trial_ends_at = None
            subscription.current_period_start = now
            subscription.current_period_end = add_months(now, 1)
        else:
            copy(subscription, subscription.plan)
            month_end = add_months(subscription.current_period_start, 1)
            if subscription.current_period_end > month_end > now:  # an annual period: monthly from now on
                subscription.current_period_end = month_end
        if subscription.next_plan_id:
            subscription.next_billing_period = "monthly"
        subscription.save()

    has_plan = Subscription.objects.filter(status__in=open_statuses).values("institution_id")
    for institution in InstitutionProfile.objects.filter(status="APPROVED").exclude(pk__in=has_plan):
        subscription = Subscription(
            institution=institution,
            status="active",
            current_period_start=now,
            current_period_end=add_months(now, 1),
        )
        copy(subscription, starter)
        subscription.save()


class Migration(migrations.Migration):
    dependencies = [
        ("billing", "0006_pricing_v2"),
        ("institutions", "0017_staff_messages"),
    ]

    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
