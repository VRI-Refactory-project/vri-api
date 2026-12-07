"""Institution billing, batch 2: the one charging rule (who pays, minutes, interpreter earnings) and usage."""

from datetime import timedelta
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.institutions.test_sessions import make_staff
from apps.institutions.test_staff import make_institution
from apps.service_requests.models import ServiceRequest
from apps.service_requests.services import create_request, end_session, respond_to_offer
from apps.service_requests.test_offers import make_interpreter
from apps.wallet import services as wallet
from apps.wallet.models import WalletEntry

from . import charging, pdf, services
from .models import Invoice, Plan, SessionCharge, Subscription

User = get_user_model()


@override_settings(
    INTERPRETER_RATE_PER_MINUTE=250,
    BILLING_MAX_SESSION_MINUTES=120,
    BILLING_TRIAL_MINUTES=60,
    BILLING_TRIAL_DAYS=7,
    BILLING_RENEWAL_NOTICE_DAYS=5,
    FRONTEND_URL="https://web.test",
)
class ChargingBase(APITestCase):
    def setUp(self):
        for target in (
            "apps.service_requests.services.end_room",
            "apps.service_requests.status_broadcast.send_to_session",
        ):
            patcher = mock.patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.admin = make_institution("0700002000", "Mulago Hospital")
        self.institution = self.admin.institution_staff.institution
        self.staff = make_staff(self.admin)
        self.plan = Plan.objects.get(name="Standard")
        # One interpreter, free again after each session, so every request is offered to them.
        self.interpreter = make_interpreter()

    def session(self, requester, minutes=25, *, emergency=False, end=True):
        """A session `requester` asked for, accepted, lasting `minutes`, and ended (unless end=False)."""
        interpreter = self.interpreter
        kwargs = {"priority": ServiceRequest.Priority.EMERGENCY} if emergency else {}
        request, _ = create_request(requester=requester, **kwargs)
        respond_to_offer(request.offers.get(), "accept")
        request.refresh_from_db()
        ServiceRequest.objects.filter(pk=request.pk).update(
            assigned_at=timezone.now() - timedelta(minutes=minutes)
        )
        request.refresh_from_db()
        if end:
            with self.captureOnCommitCallbacks(execute=True):
                end_session(request, ended_by=requester, close_room=False)
            request.refresh_from_db()
        return request, interpreter

    def subscribe(self):
        self.client.force_authenticate(self.admin)
        self.client.post(
            reverse("billing-subscription"),
            {"plan": self.plan.pk, "billing_period": "monthly"},
        )
        return Subscription.objects.get(institution=self.institution)


class ChargingRuleTests(ChargingBase):
    def test_a_staff_session_uses_institution_minutes_and_pays_the_interpreter(self):
        request, interpreter = self.session(self.staff, minutes=25)

        charge = SessionCharge.objects.get(service_request=request)
        self.assertEqual(charge.payer, SessionCharge.Payer.INSTITUTION)
        self.assertEqual(charge.institution, self.institution)
        self.assertEqual(charge.minutes, 25)
        self.assertEqual(charge.interpreter_earning, 25 * 250)
        entry = WalletEntry.objects.get(
            user=interpreter.user, kind=WalletEntry.Kind.SESSION_EARNING
        )
        self.assertEqual(
            (entry.amount, entry.status), (6250, WalletEntry.Status.COMPLETED)
        )
        self.assertEqual(wallet.balance(interpreter.user)["available"], 6250)

    def test_an_administrators_own_session_counts_for_the_institution_too(self):
        request, _ = self.session(self.admin, minutes=10)
        self.assertEqual(
            SessionCharge.objects.get(service_request=request).institution,
            self.institution,
        )

    def test_ending_a_session_twice_pays_once(self):
        request, interpreter = self.session(self.staff, minutes=5)
        with self.captureOnCommitCallbacks(execute=True):
            end_session(request, close_room=False)
        charging.charge_session(request)

        self.assertEqual(SessionCharge.objects.count(), 1)
        self.assertEqual(WalletEntry.objects.filter(user=interpreter.user).count(), 1)

    def test_a_long_session_counts_for_at_most_two_hours(self):
        request, _ = self.session(self.staff, minutes=300)
        self.assertEqual(
            SessionCharge.objects.get(service_request=request).minutes, 120
        )

    def test_emergencies_are_marked(self):
        request, _ = self.session(self.staff, minutes=3, emergency=True)
        self.assertTrue(SessionCharge.objects.get(service_request=request).emergency)

    def test_a_charging_failure_never_stops_a_session_ending(self):
        with mock.patch(
            "apps.billing.charging.charge_session", side_effect=RuntimeError("boom")
        ):
            with self.assertLogs("apps.billing.charging", "ERROR"):
                request, _ = self.session(self.staff, minutes=5)
        self.assertEqual(request.status, ServiceRequest.Status.COMPLETED)

    @override_settings(INTERPRETER_RATE_PER_MINUTE=300)
    def test_the_rate_is_kept_with_the_session(self):
        request, _ = self.session(self.staff, minutes=10)
        charge = SessionCharge.objects.get(service_request=request)
        self.assertEqual(
            (charge.interpreter_rate, charge.interpreter_earning), (300, 3000)
        )


class UsageTests(ChargingBase):
    def test_no_plan_means_no_usage(self):
        self.client.force_authenticate(self.admin)
        self.assertEqual(
            self.client.get(reverse("billing-usage")).data, {"usage": None}
        )

    def test_staff_cannot_see_usage(self):
        self.client.force_authenticate(self.staff)
        self.assertEqual(
            self.client.get(reverse("billing-usage")).status_code,
            status.HTTP_403_FORBIDDEN,
        )

    def test_trial_minutes_by_staff_member(self):
        self.subscribe()
        self.session(self.staff, minutes=20)
        self.session(self.staff, minutes=15, emergency=True)
        self.session(self.admin, minutes=5)

        usage = self.client.get(reverse("billing-usage")).data["usage"]

        self.assertTrue(usage["trial"])
        self.assertEqual(
            (usage["allowance"], usage["used"], usage["remaining"]), (60, 40, 20)
        )
        self.assertEqual(usage["percent"], 67)
        self.assertEqual(usage["by_staff"][0]["minutes"], 35)
        self.assertEqual(usage["by_staff"][0]["sessions"], 2)
        self.assertEqual(len(usage["sessions"]), 3)
        self.assertEqual(sum(s["emergency"] for s in usage["sessions"]), 1)

    def test_minutes_over_the_allowance_are_shown(self):
        self.subscribe()
        self.session(self.staff, minutes=70)
        usage = self.client.get(reverse("billing-usage")).data["usage"]
        self.assertEqual(
            (usage["remaining"], usage["over"], usage["percent"]), (0, 10, 100)
        )

    def test_after_the_trial_the_window_is_the_month_with_the_plan_minutes(self):
        subscription = self.subscribe()
        services.sweep(now=subscription.trial_ends_at + timedelta(minutes=1))
        subscription.refresh_from_db()

        start, end, allowance = charging.usage_window(
            subscription, now=subscription.current_period_start
        )
        self.assertEqual(
            (start, end, allowance),
            (subscription.current_period_start, subscription.current_period_end, 1000),
        )

    def test_an_annual_plans_minutes_are_per_month(self):
        subscription = self.subscribe()
        Subscription.objects.filter(pk=subscription.pk).update(
            status=Subscription.Status.ACTIVE,
            billing_period="annual",
            current_period_end=services.add_months(
                subscription.current_period_start, 12
            ),
        )
        subscription.refresh_from_db()
        later = services.add_months(subscription.current_period_start, 3) + timedelta(
            days=2
        )

        start, end, _ = charging.usage_window(subscription, now=later)

        self.assertEqual(
            start, services.add_months(subscription.current_period_start, 3)
        )
        self.assertEqual(end, services.add_months(subscription.current_period_start, 4))

    def test_another_institutions_sessions_never_count(self):
        self.subscribe()
        other_admin = make_institution("0700003000", "Nsambya Hospital")
        self.session(make_staff(other_admin), minutes=30)
        usage = self.client.get(reverse("billing-usage")).data["usage"]
        self.assertEqual(usage["used"], 0)


class RenewalAndBackfillTests(ChargingBase):
    def test_the_renewal_invoice_says_how_many_minutes_were_used(self):
        subscription = self.subscribe()
        services.sweep(
            now=subscription.trial_ends_at + timedelta(minutes=1)
        )  # first invoice
        subscription.refresh_from_db()
        self.session(self.staff, minutes=30)
        SessionCharge.objects.update(
            ended_at=subscription.current_period_start + timedelta(days=1)
        )

        services.sweep(now=subscription.current_period_end - timedelta(days=5))

        renewal = Invoice.objects.order_by("issued_at", "id").last()
        notes = [line for line in renewal.lines.all() if line.amount == 0]
        self.assertEqual(len(notes), 1)
        self.assertIn("30 of 1,000", notes[0].description)
        self.assertEqual(
            renewal.subtotal, self.plan.monthly_price
        )  # the note costs nothing
        self.assertTrue(pdf.invoice_pdf(renewal).startswith(b"%PDF-"))

    def test_backfill_records_earlier_sessions_without_paying(self):
        self.subscribe()
        with mock.patch(
            "apps.billing.charging.charge_session_safely"
        ):  # as before batch 2
            request, interpreter = self.session(self.staff, minutes=12)
        self.assertFalse(SessionCharge.objects.exists())

        out = StringIO()
        call_command("billing_backfill_usage", stdout=out)
        call_command("billing_backfill_usage", stdout=StringIO())  # twice is fine

        self.assertIn("Recorded 1", out.getvalue())
        charge = SessionCharge.objects.get(service_request=request)
        self.assertEqual(charge.minutes, 12)
        self.assertIsNone(charge.earning_entry)
        self.assertFalse(WalletEntry.objects.filter(user=interpreter.user).exists())

    def test_backfill_can_pay_the_interpreters(self):
        self.subscribe()
        with mock.patch("apps.billing.charging.charge_session_safely"):
            _, interpreter = self.session(self.staff, minutes=4)
        call_command("billing_backfill_usage", "--pay-interpreters", stdout=StringIO())
        self.assertEqual(wallet.balance(interpreter.user)["available"], 1000)
