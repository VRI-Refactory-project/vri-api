"""Institution billing, pricing v2: calls paused for an unpaid invoice (2 emergency calls allowed), running
out of included minutes never stops calls, and the low-minutes / renewal reminders."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status

from apps.institutions.models import InstitutionAlert
from apps.notifications.models import Notification
from apps.service_requests.models import ServiceRequest
from apps.service_requests.services import create_request
from apps.service_requests.test_offers import make_user

from . import limits, services
from .models import BillingAlert, Invoice, SessionCharge
from .test_charging import ChargingBase

User = get_user_model()
EMERGENCY = ServiceRequest.Priority.EMERGENCY


class Base(ChargingBase):
    def ask(self, user, *, emergency=False):
        """Ask for an interpreter through the API, as `user`."""
        self.client.force_authenticate(user)
        body = {"specialisation_required": "GENERAL"}
        if emergency:
            body["priority"] = EMERGENCY
        return self.client.post(reverse("service-request-list-create"), body, format="json")

    def long_overdue_invoice(self):
        """An unpaid invoice 15 days past its due date (normal calls paused)."""
        invoice = services.issue_invoice(self.institution, [("Standard plan", 1, 55_000)])
        Invoice.objects.filter(pk=invoice.pk).update(
            status=Invoice.Status.OVERDUE, due_date=timezone.localdate() - timedelta(days=15)
        )
        invoice.refresh_from_db()
        return invoice


class MinutesNeverStopCallsTests(Base):
    def test_calls_carry_on_after_the_included_minutes_are_used(self):
        self.on_plan(self.standard)
        self.use_up_trial()
        self.session(self.staff, minutes=110)
        SessionCharge.objects.filter(trial=False).update(units=200)  # 50 over the 150 included
        self.assertIsNone(limits.access_problem(self.institution))
        self.assertEqual(self.ask(self.staff).status_code, status.HTTP_201_CREATED)


class PausedCallsTests(Base):
    def setUp(self):
        super().setUp()
        self.on_plan()
        self.invoice = self.long_overdue_invoice()

    def test_overdue_up_to_fourteen_days_still_works(self):
        Invoice.objects.filter(pk=self.invoice.pk).update(due_date=timezone.localdate() - timedelta(days=14))
        self.assertEqual(self.ask(self.staff).status_code, status.HTTP_201_CREATED)

    def test_normal_calls_are_paused_with_two_emergency_calls_left(self):
        refused = self.ask(self.staff)
        self.assertEqual((refused.status_code, refused.data["code"]), (403, "invoice_overdue"))
        self.assertEqual(
            refused.data["detail"],
            "Calls are paused until your institution's subscription is paid. Only 2 emergency calls can be made "
            "until then.",
        )

    def test_only_two_emergency_calls_then_emergencies_are_paused_too(self):
        other = self.admin  # one open request per person, so two people make the two calls
        self.assertEqual(self.ask(self.staff, emergency=True).status_code, status.HTTP_201_CREATED)
        self.assertEqual(self.ask(other, emergency=True).status_code, status.HTTP_201_CREATED)

        third = self.ask(make_staff_member(self.admin), emergency=True)
        self.assertEqual((third.status_code, third.data["code"]), (403, "emergency_calls_used"))
        self.assertEqual(limits.emergency_calls_left(self.institution), 0)

    def test_signconnect_admins_are_told_of_an_emergency_while_paused(self):
        signconnect = make_user(User.Role.ADMIN)
        self.ask(self.staff, emergency=True)
        self.assertTrue(Notification.objects.filter(user=signconnect, title__contains="emergency call").exists())
        self.assertTrue(InstitutionAlert.objects.filter(title="Emergency call while calls are paused").exists())

    def test_paying_lifts_the_pause_and_resets_the_emergency_calls(self):
        self.ask(self.staff, emergency=True)
        services.mark_paid(self.invoice, "FT1", self.admin)
        self.assertIsNone(limits.access_problem(self.institution))
        self.assertIsNone(limits.emergency_calls_left(self.institution))

    def test_new_bookings_are_paused_but_bookings_made_earlier_are_honoured(self):
        self.client.force_authenticate(self.staff)
        day = timezone.localdate() + timedelta(days=2)
        booking = self.client.post(
            reverse("interpreters:schedule-session"),
            {"date": str(day), "time": "10:00", "duration": 30, "session_type": "medical"},
            format="json",
        )
        self.assertEqual((booking.status_code, booking.data["code"]), (403, "invoice_overdue"))
        _, created = create_request(requester=self.staff, check_billing=False)  # a booked session's call
        self.assertTrue(created)

    def test_the_institution_and_its_staff_are_told_once(self):
        with self.captureOnCommitCallbacks(execute=True):
            services.sweep()
            services.sweep()
        self.assertEqual(BillingAlert.objects.filter(kind=BillingAlert.Kind.OVERDUE_LIMIT).count(), 1)
        self.assertTrue(Notification.objects.filter(user=self.staff, title="Calls paused").exists())
        self.assertTrue(any("calls paused" in m.subject for m in mail.outbox))

    def test_usage_says_calls_are_paused_and_how_many_emergency_calls_are_left(self):
        self.client.force_authenticate(self.admin)
        usage = self.client.get(reverse("billing-usage")).data["usage"]
        self.assertEqual((usage["limited"]["code"], usage["emergency_calls_left"]), ("invoice_overdue", 2))

    def test_deaf_users_are_never_paused_by_institution_billing(self):
        deaf = make_user(User.Role.DEAF_HOH)
        self.assertEqual(self.ask(deaf).status_code, status.HTTP_201_CREATED)


class NoPlanTests(Base):
    @override_settings(BILLING_REQUIRE_PLAN=True)
    def test_with_the_switch_on_and_no_plan_normal_calls_are_paused(self):
        services.default_plan().__class__.objects.update(is_default=False, is_active=False)  # nothing to fall back on
        refused = self.ask(self.staff)
        self.assertEqual((refused.status_code, refused.data["code"]), (403, "no_plan"))
        self.assertEqual(self.ask(self.staff, emergency=True).status_code, status.HTTP_201_CREATED)


class ReminderTests(Base):
    def test_fifty_minutes_left_tells_the_admins_and_the_staff_once(self):
        self.on_plan(self.standard)
        self.use_up_trial()
        with self.captureOnCommitCallbacks(execute=True):
            self.session(self.staff, minutes=100)  # 50 of 150 left
        with self.captureOnCommitCallbacks(execute=True):
            self.session(self.staff, minutes=5)  # not again this month

        alerts = InstitutionAlert.objects.filter(title="Only 50 minutes left this month")
        self.assertEqual(alerts.count(), 1)
        self.assertIn("Please renew your minutes to keep the service running", alerts.get().message)
        self.assertIn("Your Standard plan renews on", alerts.get().message)
        staff_notice = Notification.objects.get(user=self.staff, title="Minutes running low")
        self.assertNotIn("UGX", staff_notice.body)  # staff never see prices
        self.assertTrue(any(m.subject == "Only 50 minutes left this month" for m in mail.outbox))

    def test_no_minute_warning_on_starter(self):
        self.on_plan()
        self.use_up_trial()
        self.session(self.staff, minutes=100)
        self.assertFalse(BillingAlert.objects.filter(kind=BillingAlert.Kind.LOW_MINUTES).exists())

    def test_a_week_before_a_plan_with_a_fee_renews(self):
        subscription = self.on_plan(self.premium)
        a_week_before = subscription.current_period_end - timedelta(days=7)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(services.sweep(now=a_week_before)["renewal_reminders"], 1)
            self.assertEqual(services.sweep(now=a_week_before + timedelta(hours=1))["renewal_reminders"], 0)
        self.assertTrue(InstitutionAlert.objects.filter(title__startswith="Your Premium plan renews on").exists())

    def test_no_renewal_reminder_without_a_fee(self):
        subscription = self.on_plan()
        counts = services.sweep(now=subscription.current_period_end - timedelta(days=6))
        self.assertEqual(counts["renewal_reminders"], 0)


def make_staff_member(admin):
    from apps.institutions.test_sessions import make_staff

    return make_staff(admin, name="Nurse Akello")
