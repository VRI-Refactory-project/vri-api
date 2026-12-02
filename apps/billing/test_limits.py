"""Institution billing, batch 3: limits (never for emergencies), alerts, top-ups and overage."""

from datetime import timedelta

from django.core import mail
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status

from apps.institutions.models import InstitutionAlert
from apps.service_requests.models import ServiceRequest
from apps.service_requests.services import create_request

from . import limits, services
from .models import BillingAlert, Invoice, SessionCharge, Subscription, TopUp, UsageWindowClose
from .test_charging import ChargingBase

EMERGENCY = ServiceRequest.Priority.EMERGENCY


def past_due(invoice, days):
    """A moment `days` days after the invoice's due date, at midday."""
    return timezone.make_aware(
        timezone.datetime.combine(invoice.due_date + timedelta(days=days), timezone.datetime.min.time())
    ) + timedelta(hours=12)


@override_settings(
    BILLING_OVERAGE_RATE_PER_MINUTE=600,
    BILLING_TOPUP_PACKS="100:55000,500:250000",
    BILLING_OVERDUE_GRACE_DAYS=14,
    BILLING_USAGE_WARNING_PERCENT=80,
    BILLING_REQUIRE_PLAN=False,
    BILLING_PAYMENT_TERMS_DAYS=14,
)
class LimitsBase(ChargingBase):
    def ask(self, user, *, emergency=False):
        """Ask for an interpreter through the API, as `user`."""
        self.client.force_authenticate(user)
        body = {"specialisation_required": "GENERAL"}
        if emergency:
            body["priority"] = EMERGENCY
        return self.client.post(reverse("service-request-list-create"), body, format="json")

    def use_minutes(self, minutes, *, ended_at=None):
        """A finished staff session of `minutes`, ending now (or at `ended_at`)."""
        request, _ = self.session(self.staff, minutes=minutes)
        if ended_at:
            SessionCharge.objects.filter(service_request=request).update(ended_at=ended_at)
        return request

    def activate(self, subscription=None):
        """End the trial a minute ago: the subscription is active (its first month started a minute ago),
        with its first invoice."""
        subscription = subscription or Subscription.objects.get(institution=self.institution)
        now = timezone.now()
        Subscription.objects.filter(pk=subscription.pk).update(
            trial_ends_at=now - timedelta(minutes=1), current_period_end=now - timedelta(minutes=1)
        )
        services.sweep(now=now)
        subscription.refresh_from_db()
        return subscription


class MinutesLimitTests(LimitsBase):
    def test_used_up_trial_minutes_stop_non_emergency_requests_only(self):
        self.subscribe()
        self.use_minutes(60)

        refused = self.ask(self.staff)
        self.assertEqual(refused.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(refused.data["code"], "minutes_used_up")
        self.assertIn("Emergency requests still work", refused.data["detail"])

        self.assertEqual(self.ask(self.staff, emergency=True).status_code, status.HTTP_201_CREATED)

    def test_minutes_left_means_requests_go_through(self):
        self.subscribe()
        self.use_minutes(59)
        self.assertEqual(self.ask(self.staff).status_code, status.HTTP_201_CREATED)

    def test_an_administrators_own_request_is_limited_too(self):
        self.subscribe()
        self.use_minutes(60)
        self.assertEqual(self.ask(self.admin).data["code"], "minutes_used_up")

    def test_new_bookings_are_refused_but_a_replacement_for_a_booking_is_not(self):
        self.subscribe()
        self.use_minutes(60)

        self.client.force_authenticate(self.staff)
        day = timezone.localdate() + timedelta(days=2)
        booking = self.client.post(
            reverse("interpreters:schedule-session"),
            {"date": str(day), "time": "10:00", "duration": 30, "session_type": "medical"},
            format="json",
        )
        self.assertEqual(booking.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(booking.data["code"], "minutes_used_up")

        request, created = create_request(requester=self.staff, check_billing=False)
        self.assertTrue(created)

    def test_deaf_users_are_never_limited_by_institution_billing(self):
        from apps.service_requests.test_offers import make_user
        from django.contrib.auth import get_user_model

        deaf = make_user(get_user_model().Role.DEAF_HOH)
        self.assertEqual(self.ask(deaf).status_code, status.HTTP_201_CREATED)

    def test_usage_says_why_sessions_are_limited(self):
        self.subscribe()
        self.use_minutes(60)
        self.client.force_authenticate(self.admin)
        usage = self.client.get(reverse("billing-usage")).data["usage"]
        self.assertEqual(usage["limited"]["code"], "minutes_used_up")


class NoPlanTests(LimitsBase):
    def test_without_a_plan_everything_works_until_the_switch_is_on(self):
        self.assertEqual(self.ask(self.staff).status_code, status.HTTP_201_CREATED)

    @override_settings(BILLING_REQUIRE_PLAN=True)
    def test_with_the_switch_on_only_emergencies_work_without_a_plan(self):
        refused = self.ask(self.staff)
        self.assertEqual((refused.status_code, refused.data["code"]), (403, "no_plan"))
        self.assertEqual(self.ask(self.staff, emergency=True).status_code, status.HTTP_201_CREATED)


class OverdueLimitTests(LimitsBase):
    def setUp(self):
        super().setUp()
        self.subscribe()
        self.subscription = self.activate()
        self.invoice = Invoice.objects.get()

    def test_overdue_up_to_the_grace_days_still_works(self):
        services.sweep(now=past_due(self.invoice, 14))
        self.assertIsNone(limits.access_problem(self.institution, past_due(self.invoice, 14)))

    def test_long_overdue_means_emergencies_only_until_paid(self):
        later = past_due(self.invoice, 15)
        counts = services.sweep(now=later)
        self.assertEqual(counts["overdue_limited"], 1)
        self.assertEqual(limits.access_problem(self.institution, later).code, "invoice_overdue")
        self.assertTrue(InstitutionAlert.objects.filter(title__startswith="Only emergency").exists())
        services.sweep(now=later + timedelta(minutes=1))
        self.assertEqual(BillingAlert.objects.filter(kind=BillingAlert.Kind.OVERDUE_LIMIT).count(), 1)

        services.mark_paid(self.invoice, "FT1", self.admin)
        self.assertIsNone(limits.access_problem(self.institution, later))


class AlertTests(LimitsBase):
    def test_eighty_percent_then_all_used_each_once(self):
        self.subscribe()
        with self.captureOnCommitCallbacks(execute=True):
            self.use_minutes(50)  # 83% of 60
        with self.captureOnCommitCallbacks(execute=True):
            self.use_minutes(1)  # still over 80%: not again
        self.assertEqual(InstitutionAlert.objects.filter(title="80% of minutes used").count(), 1)
        self.assertTrue(any("80%" in m.subject for m in mail.outbox))

        with self.captureOnCommitCallbacks(execute=True):
            self.use_minutes(9)  # 60 of 60
        self.assertEqual(InstitutionAlert.objects.filter(title="All minutes used").count(), 1)
        self.assertTrue(any(m.subject == "Your SignConnect minutes are used up" for m in mail.outbox))


class TopUpTests(LimitsBase):
    def buy(self, minutes=100):
        self.client.force_authenticate(self.admin)
        return self.client.post(reverse("billing-topups"), {"minutes": minutes}, format="json")

    def test_no_top_ups_during_the_trial(self):
        self.subscribe()
        self.assertEqual(self.client.get(reverse("billing-topups")).data["available"], False)
        self.assertIn("free trial", self.buy().data["detail"])

    def test_buying_adds_minutes_at_once_and_issues_an_invoice(self):
        self.subscribe()
        subscription = self.activate()
        self.use_minutes(5)
        SessionCharge.objects.update(minutes=1000)  # the month's 1,000 plan minutes are used up
        self.assertEqual(self.ask(self.staff).data["code"], "minutes_used_up")

        response = self.buy(100)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        invoice = Invoice.objects.get(kind=Invoice.Kind.TOPUP)
        self.assertEqual((invoice.subtotal, invoice.total), (55_000, 64_900))
        self.assertEqual(TopUp.objects.get().valid_until, subscription.current_period_end)
        self.assertEqual(self.ask(self.staff).status_code, status.HTTP_201_CREATED)
        self.client.force_authenticate(self.admin)
        usage = self.client.get(reverse("billing-usage")).data["usage"]
        self.assertEqual((usage["plan_minutes"], usage["topup_minutes"], usage["allowance"]), (1000, 100, 1100))

    def test_only_the_packs_on_offer(self):
        self.subscribe()
        self.activate()
        self.assertEqual(self.buy(42).status_code, status.HTTP_400_BAD_REQUEST)

    def test_staff_cannot_buy(self):
        self.subscribe()
        self.activate()
        self.client.force_authenticate(self.staff)
        response = self.client.post(reverse("billing-topups"), {"minutes": 100}, format="json")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class OverageTests(LimitsBase):
    def setUp(self):
        super().setUp()
        self.subscribe()
        self.subscription = self.activate()
        self.start, self.end = self.subscription.current_period_start, self.subscription.current_period_end

    def close_month(self):
        return services.sweep(now=self.end + timedelta(minutes=1))

    def test_minutes_over_the_plan_are_invoiced_when_the_month_closes(self):
        self.use_minutes(120, ended_at=self.start + timedelta(days=1))
        SessionCharge.objects.update(minutes=1045)  # 45 over the 1,000 plan minutes

        counts = self.close_month()

        self.assertEqual(counts["months_closed"], 1)
        close = UsageWindowClose.objects.get()
        self.assertEqual((close.used, close.overage), (1045, 45))
        invoice = close.invoice
        self.assertEqual(invoice.kind, Invoice.Kind.OVERAGE)
        self.assertEqual(invoice.subtotal, 45 * 600)
        self.close_month()  # once only
        self.assertEqual(Invoice.objects.filter(kind=Invoice.Kind.OVERAGE).count(), 1)

    def test_top_up_minutes_are_used_before_overage(self):
        limits.buy_topup(self.subscription, 100, self.admin, now=self.start + timedelta(days=1))
        self.use_minutes(5, ended_at=self.start + timedelta(days=2))
        SessionCharge.objects.update(minutes=1130)  # 130 over: 100 from the top-up, 30 overage

        self.close_month()

        close = UsageWindowClose.objects.get()
        self.assertEqual((close.topup_used, close.overage), (100, 30))
        self.assertEqual(close.invoice.subtotal, 30 * 600)

    def test_no_overage_no_invoice(self):
        self.use_minutes(10, ended_at=self.start + timedelta(days=1))
        self.close_month()
        self.assertIsNone(UsageWindowClose.objects.get().invoice)
        self.assertFalse(Invoice.objects.filter(kind=Invoice.Kind.OVERAGE).exists())

    def test_the_trial_is_never_charged_for_overage(self):
        self.assertFalse(UsageWindowClose.objects.exists())  # the trial closed without a window

    def test_an_annual_plans_months_close_one_by_one(self):
        Subscription.objects.filter(pk=self.subscription.pk).update(
            billing_period="annual", current_period_end=services.add_months(self.start, 12)
        )
        services.sweep(now=services.add_months(self.start, 3) + timedelta(hours=1))
        self.assertEqual(UsageWindowClose.objects.count(), 3)
        self.subscription.refresh_from_db()
        self.assertEqual(self.subscription.usage_closed_until, services.add_months(self.start, 3))

    def test_a_cancelled_subscription_closes_its_last_month(self):
        services.cancel(self.subscription, self.admin)
        self.use_minutes(10, ended_at=self.start + timedelta(days=1))
        SessionCharge.objects.update(minutes=1010)
        self.close_month()
        self.assertEqual(UsageWindowClose.objects.get().overage, 10)
        self.assertEqual(Subscription.objects.get().status, Subscription.Status.CANCELLED)
