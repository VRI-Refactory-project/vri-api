# One-off bookings without an account (2026-12-15): each accepted booking has its own link, and the organisations
# never sign in. Existing accepted bookings get a link code; the accounts made for them earlier lose their
# sign-in (no password, no email on the login; the email stays on the billing details, where invoices go).

import secrets

from django.contrib.auth.hashers import make_password
from django.db import migrations, models


def forward(apps, schema_editor):
    OneOffBooking = apps.get_model("billing", "OneOffBooking")
    User = apps.get_model("accounts", "User")
    for booking in OneOffBooking.objects.filter(status__in=("accepted", "confirmed"), access_code__isnull=True):
        booking.access_code = secrets.token_urlsafe(24)
        booking.save(update_fields=["access_code"])
    users = OneOffBooking.objects.filter(institution__isnull=False).values("institution__user")
    for user in User.objects.filter(pk__in=users):
        user.password = make_password(None)  # unusable: nobody can sign in with it
        user.email = None
        user.must_change_password = False
        user.save(update_fields=["password", "email", "must_change_password"])


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0006_availabilityperiod"),
        ("billing", "0013_release_held_earnings"),
    ]

    operations = [
        migrations.AddField(
            model_name="oneoffbooking",
            name="access_code",
            field=models.CharField(blank=True, editable=False, max_length=64, null=True, unique=True),
        ),
        migrations.AlterField(
            model_name="oneoffbooking",
            name="status",
            field=models.CharField(
                choices=[
                    ("requested", "Waiting for review"),
                    ("accepted", "Booked, waiting for payment"),
                    ("confirmed", "Booked and paid"),
                    ("declined", "Declined"),
                ],
                db_index=True,
                default="requested",
                max_length=10,
            ),
        ),
        migrations.RunPython(forward, migrations.RunPython.noop),
    ]
