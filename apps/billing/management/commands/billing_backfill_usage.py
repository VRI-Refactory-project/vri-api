"""Record usage for institution sessions that ended before charging existed (batch 2), once.

Only the sessions in each institution's current usage window (this month, or the trial) are recorded, so
this month's usage bar is complete. They count minutes only: no interpreter earnings are paid for them
(pass --pay-interpreters to pay those too). Safe to run more than once: a session is recorded once.
"""

from django.core.management.base import BaseCommand

from apps.billing import charging
from apps.billing.models import SessionCharge, Subscription
from apps.billing.services import OPEN
from apps.service_requests.models import ServiceRequest


class Command(BaseCommand):
    help = "Record this month's earlier institution sessions as usage (no interpreter pay unless asked)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--pay-interpreters", action="store_true", help="Also pay the interpreters' earnings for them."
        )

    def handle(self, *args, **options):
        recorded = 0
        for subscription in Subscription.objects.filter(status__in=OPEN).select_related("institution"):
            start, end, _ = charging.usage_window(subscription)
            sessions = ServiceRequest.objects.filter(
                institution=subscription.institution,
                status=ServiceRequest.Status.COMPLETED,
                assigned_at__isnull=False,
                ended_at__gte=start,
                ended_at__lt=end,
            ).exclude(pk__in=SessionCharge.objects.values("service_request_id"))
            for session in sessions:
                if charging.charge_session(session, pay_interpreter=options["pay_interpreters"]):
                    recorded += 1
        self.stdout.write(f"Recorded {recorded} session(s).")
