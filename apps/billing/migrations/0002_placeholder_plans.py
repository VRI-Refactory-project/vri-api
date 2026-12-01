"""The starting price plans. PLACEHOLDERS: the client will give the real prices, which a SignConnect
administrator then sets on the Billing page (no code change). Whole UGX, VAT-exclusive."""

from django.db import migrations

PLANS = [
    # name, minutes per month, monthly price, annual price (2 months free), description
    ("Starter", 300, 150_000, 1_500_000, "For occasional use: about 5 hours a month."),
    ("Standard", 1_000, 400_000, 4_000_000, "For regular use: about 16 hours a month."),
    ("Premium", 3_000, 1_050_000, 10_500_000, "For daily use: about 50 hours a month."),
]


def add_plans(apps, schema_editor):
    Plan = apps.get_model("billing", "Plan")
    for order, (name, minutes, monthly, annual, description) in enumerate(PLANS):
        Plan.objects.get_or_create(
            name=name,
            defaults={
                "minutes_per_month": minutes,
                "monthly_price": monthly,
                "annual_price": annual,
                "description": description,
                "sort_order": order,
            },
        )


class Migration(migrations.Migration):
    dependencies = [("billing", "0001_initial")]

    operations = [migrations.RunPython(add_plans, migrations.RunPython.noop)]
