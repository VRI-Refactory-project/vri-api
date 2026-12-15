"""Interpreters are paid after every session (decided 2026-12-14): the 14-day wait and the wait for an
institution's invoice are gone. Every earning still held back becomes available now.

It lives in billing (not wallet) so the wallet app's migrations stay free for the payment-provider work.
Reversing it does nothing: the old holds are not put back.
"""

from django.db import migrations
from django.utils import timezone


def release(apps, schema_editor):
    WalletEntry = apps.get_model("wallet", "WalletEntry")
    earnings = WalletEntry.objects.filter(kind="session_earning")
    now = timezone.now()
    earnings.filter(status="pending").update(status="completed", completed_at=now)
    earnings.filter(available_at__isnull=False).update(available_at=None)


class Migration(migrations.Migration):
    dependencies = [
        ("billing", "0012_one_off_bookings"),
        ("wallet", "0006_payout_bank_and_charge"),
    ]

    operations = [migrations.RunPython(release, migrations.RunPython.noop)]
