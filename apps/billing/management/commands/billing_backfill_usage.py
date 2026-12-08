"""Record usage for institution sessions that ended this month but were never recorded, once.

Only the sessions in each institution's current month are recorded, so this month's usage is complete.
They count against the plan, but no interpreter earnings are paid for them (pass --pay-interpreters to pay
those too). Safe to run more than once: a session is recorded once.
"""

from django.core.management.base import BaseCommand

from apps.billing import charging
from apps.billing.models import SessionCharge, Subscription
from apps.billing.services import OPEN
from apps.service_requests.models import ServiceRequest


class Command(BaseCommand):
    help = "Record this month's unrecorded institution sessions as usage (no interpreter pay unless asked)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--pay-interpreters", action="store_true", help="Also pay the interpreters' earnings for them."
        )

    def handle(self, *args, **options):
        recorded = 0
        for subscription in Subscription.objects.filter(status__in=OPEN).select_related("institution"):
            sessions = ServiceRequest.objects.filter(
                institution=subscription.institution,
                status=ServiceRequest.Status.COMPLETED,
                assigned_at__isnull=False,
                ended_at__gte=subscription.current_period_start,
                ended_at__lt=subscription.current_period_end,
            ).exclude(pk__in=SessionCharge.objects.values("service_request_id"))
            for session in sessions.order_by("ended_at"):
                if charging.charge_session(session, pay_interpreter=options["pay_interpreters"]):
                    recorded += 1
        self.stdout.write(f"Recorded {recorded} session(s).")
