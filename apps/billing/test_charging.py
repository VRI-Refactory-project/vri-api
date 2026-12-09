"""Institution billing, pricing v2: the one charging rule (who pays, trial calls, long calls, the interpreters'
share) and the usage an institution administrator sees."""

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
from apps.realtime.models import VideoSession
from apps.service_requests.models import ServiceRequest
from apps.service_requests.services import create_request, end_session, respond_to_offer
from apps.service_requests.test_offers import make_interpreter, make_user
from apps.wallet import services as wallet
from apps.wallet.models import WalletEntry

from . import charging, services
from .models import Plan, SessionCharge, Subscription

User = get_user_model()

PRICING = dict(
    BILLING_TRIAL_CALLS=5,
    BILLING_TRIAL_CALL_MINUTES=10,
    BILLING_MAX_SESSION_MINUTES=480,
    INTERPRETER_RATE_PER_MINUTE=300,
    INTERPRETER_EARNING_WAIT_DAYS=14,
    BILLING_LOW_MINUTES_WARNING=50,
    BILLING_RENEWAL_REMINDER_DAYS=7,
    BILLING_OVERDUE_GRACE_DAYS=14,
    BILLING_EMERGENCY_CALLS_WHILE_BLOCKED=2,
    BILLING_REQUIRE_PLAN=False,
    BILLING_PAYMENT_TERMS_DAYS=14,
    BILLING_WHT_PERCENT=6,
    FRONTEND_URL="https://web.test",
)


@override_settings(**PRICING)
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
        self.starter = Plan.objects.get(name="Starter")
        self.standard = Plan.objects.get(name="Standard")
        self.premium = Plan.objects.get(name="Premium")
        # One interpreter, free again after each session, so every request is offered to them.
        self.interpreter = make_interpreter()

    def session(self, requester, minutes=25, *, emergency=False, end=True):
        """A session `requester` asked for, accepted, lasting `minutes`, and ended (unless end=False)."""
        kwargs = {"priority": ServiceRequest.Priority.EMERGENCY} if emergency else {}
        request, _ = create_request(requester=requester, **kwargs)
        respond_to_offer(request.offers.get(), "accept")
        request.refresh_from_db()
        ServiceRequest.objects.filter(pk=request.pk).update(assigned_at=timezone.now() - timedelta(minutes=minutes))
        request.refresh_from_db()
        if end:
            with self.captureOnCommitCallbacks(execute=True):
                end_session(request, ended_by=requester, close_room=False)
            request.refresh_from_db()
        return request, self.interpreter

    def on_plan(self, plan=None):
        """The institution on `plan` (Starter by default), its month starting a minute ago."""
        subscription = services.ensure_default_subscription(self.institution)
        if plan and plan != subscription.plan:
            services._copy_plan(subscription, plan)
        subscription.current_period_start = timezone.now() - timedelta(minutes=1)
        subscription.current_period_end = services.add_months(subscription.current_period_start, 1)
        subscription.save()
        return subscription

    def use_up_trial(self):
        """The institution's free trial calls are used (recorded directly, without real sessions)."""
        for _ in range(5):
            request, _ = self.session(self.staff, minutes=1)
        SessionCharge.objects.update(ended_at=timezone.now() - timedelta(days=40))


class WhoPaysTests(ChargingBase):
    def test_a_staff_session_is_the_institutions_and_pays_the_interpreter(self):
        self.on_plan(self.standard)
        self.use_up_trial()
        request, interpreter = self.session(self.staff, minutes=20)

        charge = SessionCharge.objects.get(service_request=request)
        self.assertEqual((charge.payer, charge.institution), (SessionCharge.Payer.INSTITUTION, self.institution))
        self.assertEqual((charge.minutes, charge.units, charge.plan_rate), (20, 20, 350))
        self.assertEqual(charge.interpreter_earning, 20 * 300)  # a flat 300 a minute, whatever the plan
        entry = WalletEntry.objects.get(user=interpreter.user, service_request=request)
        self.assertEqual((entry.amount, entry.kind), (6000, WalletEntry.Kind.SESSION_EARNING))
        self.assertEqual(entry.status, WalletEntry.Status.PENDING)  # until the institution pays for it

    def test_an_administrators_own_session_is_the_institutions_too(self):
        self.on_plan()
        request, _ = self.session(self.admin, minutes=10)
        self.assertEqual(SessionCharge.objects.get(service_request=request).institution, self.institution)

    def test_a_deaf_users_own_session_is_never_the_institutions(self):
        self.on_plan()
        request, interpreter = self.session(make_user(User.Role.DEAF_HOH), minutes=30)
        # The Deaf user pays for it themselves (test_deaf_charging.py): it never counts for the institution.
        charge = SessionCharge.objects.get(service_request=request)
        self.assertEqual((charge.payer, charge.institution), (SessionCharge.Payer.DEAF_USER, None))
        self.assertEqual(charging.usage(self.institution)["used"], 0)

    def test_a_session_the_staff_booked_is_the_institutions_not_the_deaf_clients(self):
        """A booked session carries the institution of the staff member who booked it."""
        self.on_plan()
        request, _ = self.session(self.staff, minutes=15)
        self.assertIsNotNone(request.institution_id)
        ServiceRequest.objects.filter(pk=request.pk).update(description="Booked session: Medical")
        self.assertEqual(SessionCharge.objects.get(service_request=request).payer, SessionCharge.Payer.INSTITUTION)

    def test_ending_a_session_twice_records_and_pays_once(self):
        self.on_plan()
        request, interpreter = self.session(self.staff, minutes=5)
        with self.captureOnCommitCallbacks(execute=True):
            end_session(request, close_room=False)
        charging.charge_session(request)
        self.assertEqual(SessionCharge.objects.count(), 1)
        self.assertEqual(WalletEntry.objects.filter(user=interpreter.user).count(), 1)

    def test_a_charging_failure_never_stops_a_session_ending(self):
        self.on_plan()
        with mock.patch("apps.billing.charging.charge_session", side_effect=RuntimeError("boom")):
            with self.assertLogs("apps.billing.charging", "ERROR"):
                request, _ = self.session(self.staff, minutes=5)
        self.assertEqual(request.status, ServiceRequest.Status.COMPLETED)


class TrialCallTests(ChargingBase):
    def test_the_first_five_calls_are_free_up_to_ten_minutes_each(self):
        self.on_plan()
        first, _ = self.session(self.staff, minutes=4)
        long_trial, _ = self.session(self.staff, minutes=25)

        short = SessionCharge.objects.get(service_request=first)
        self.assertEqual((short.trial, short.free_minutes, short.units), (True, 4, 0))
        longer = SessionCharge.objects.get(service_request=long_trial)
        self.assertEqual((longer.trial, longer.free_minutes, longer.units), (True, 10, 15))

    def test_after_five_trial_calls_every_minute_counts(self):
        self.on_plan()
        for _ in range(5):
            self.session(self.staff, minutes=2)
        sixth, _ = self.session(self.staff, minutes=8)
        charge = SessionCharge.objects.get(service_request=sixth)
        self.assertEqual((charge.trial, charge.free_minutes, charge.units), (False, 0, 8))

    def test_the_interpreter_is_paid_for_the_free_trial_minutes_too(self):
        self.on_plan()
        request, interpreter = self.session(self.staff, minutes=6)
        self.assertEqual(SessionCharge.objects.get(service_request=request).interpreter_earning, 6 * 300)


class LongCallTests(ChargingBase):
    def test_a_call_over_two_hours_counts_each_minute_once(self):
        # Long bookings are split into 2-hour blocks, each with its own interpreter: nothing counts double.
        self.on_plan(self.premium)
        self.use_up_trial()
        request, interpreter = self.session(self.staff, minutes=150)
        charge = SessionCharge.objects.get(service_request=request)
        self.assertEqual((charge.multiplier, charge.units), (1, 150))
        self.assertEqual(charge.interpreter_earning, 150 * 300)

    def test_a_call_left_running_counts_for_at_most_a_day(self):
        self.on_plan()
        self.use_up_trial()
        request, _ = self.session(self.staff, minutes=900)
        self.assertEqual(SessionCharge.objects.get(service_request=request).minutes, 480)


class ParticipantTests(ChargingBase):
    def test_the_people_in_the_call_are_counted(self):
        self.on_plan()
        request, _ = self.session(self.staff, minutes=5, end=False)
        VideoSession.objects.update_or_create(
            service_request=request, defaults={"joined_participants": ["staff-1", "interp-2", "guest-3"]}
        )
        with self.captureOnCommitCallbacks(execute=True):
            end_session(request, close_room=False)
        self.assertEqual(SessionCharge.objects.get(service_request=request).participants, 3)


class UsageTests(ChargingBase):
    def get(self):
        self.client.force_authenticate(self.admin)
        return self.client.get(reverse("billing-usage")).data["usage"]

    def test_staff_cannot_see_usage(self):
        self.client.force_authenticate(self.staff)
        self.assertEqual(self.client.get(reverse("billing-usage")).status_code, status.HTTP_403_FORBIDDEN)

    def test_included_minutes_left_and_trial_calls(self):
        self.on_plan(self.standard)
        self.session(self.staff, minutes=30)  # trial: 20 count
        usage = self.get()
        figures = (usage["plan"], usage["included"], usage["used"], usage["remaining"])
        self.assertEqual(figures, ("Standard", 150, 20, 130))
        self.assertEqual(usage["trial"], {"calls_total": 5, "calls_used": 1, "calls_left": 4, "minutes_per_call": 10})
        self.assertFalse(usage["low"])

    def test_minutes_beyond_the_included_are_shown_with_their_charge(self):
        self.on_plan(self.standard)
        self.use_up_trial()
        self.session(self.staff, minutes=100)
        self.session(self.staff, minutes=110)
        usage = self.get()
        figures = (usage["used"], usage["remaining"], usage["extra"], usage["extra_charge"])
        self.assertEqual(figures, (210, 0, 60, 21000))
        self.assertTrue(usage["low"])

    def test_on_starter_every_minute_is_charged(self):
        self.on_plan()
        self.use_up_trial()
        self.session(self.staff, minutes=30)
        usage = self.get()
        figures = (usage["included"], usage["extra"], usage["extra_charge"], usage["low"])
        self.assertEqual(figures, (0, 30, 12000, False))

    def test_long_calls_count_once(self):
        self.on_plan(self.premium)
        self.use_up_trial()
        self.session(self.staff, minutes=130)
        usage = self.get()
        self.assertEqual((usage["used"], usage["long_calls"]), (130, 0))
        self.assertFalse(usage["sessions"][0]["long_call"])


class BackfillTests(ChargingBase):
    def test_backfill_records_this_months_sessions_without_paying(self):
        self.on_plan()
        with mock.patch("apps.billing.charging.charge_session_safely"):  # as if never recorded
            request, interpreter = self.session(self.staff, minutes=12)
        out = StringIO()
        call_command("billing_backfill_usage", stdout=out)
        call_command("billing_backfill_usage", stdout=StringIO())  # twice is fine
        self.assertIn("Recorded 1", out.getvalue())
        self.assertIsNone(SessionCharge.objects.get(service_request=request).earning_entry)
        self.assertEqual(wallet.balance(interpreter.user)["available"], 0)


class DefaultPlanTests(ChargingBase):
    def test_an_approved_institution_is_put_on_starter_with_no_invoice(self):
        counts = services.sweep()
        self.assertGreaterEqual(counts["plans_started"], 1)
        subscription = Subscription.objects.get(institution=self.institution)
        self.assertEqual((subscription.plan, subscription.price, subscription.rate_per_minute), (self.starter, 0, 400))
        self.assertFalse(subscription.institution.invoices.exists())


class EarningReleaseTests(ChargingBase):
    """When an interpreter can withdraw an earning (approved 2026-12-08): institution calls wait for the
    institution to pay, then 14 days after the call; the free trial minutes are available at once."""

    # use_up_trial(): five 1-minute trial calls, each free minute paid to the interpreter at once.
    TRIAL_PAY = 5 * 300

    def entry(self, request):
        return SessionCharge.objects.get(service_request=request).earning_entry

    def close_month(self, subscription):
        """The month ends: the sweep invoices it. Returns the closing invoice and when it was issued."""
        later = subscription.current_period_end + timedelta(minutes=1)
        services.sweep(now=later)
        return subscription.institution.invoices.filter(issued_at=later).first(), later

    def balance_on(self, user, moment):
        with mock.patch("apps.wallet.services.timezone.now", return_value=moment):
            return wallet.balance(user)

    def test_an_institution_call_waits_for_the_institution_to_pay(self):
        self.on_plan()
        self.use_up_trial()
        request, interpreter = self.session(self.staff, minutes=20)
        entry = self.entry(request)
        self.assertEqual((entry.status, entry.amount), (WalletEntry.Status.PENDING, 6000))
        ended_at = SessionCharge.objects.get(service_request=request).ended_at
        self.assertEqual(entry.available_at, ended_at + timedelta(days=14))
        money = wallet.balance(interpreter.user)
        self.assertEqual((money["available"], money["pending"]), (self.TRIAL_PAY, 6000))
        self.assertEqual(charging.release_earnings(), 0)  # the month is not even over

    def test_paying_the_months_invoice_releases_it_and_it_is_withdrawable_14_days_after_the_call(self):
        subscription = self.on_plan()
        self.use_up_trial()
        request, interpreter = self.session(self.staff, minutes=20)
        invoice, later = self.close_month(subscription)
        self.assertEqual(self.entry(request).status, WalletEntry.Status.PENDING)  # invoiced, not paid

        services.mark_paid(invoice, "FT1", make_user(User.Role.ADMIN), now=later)
        entry = self.entry(request)
        self.assertEqual(entry.status, WalletEntry.Status.COMPLETED)
        self.assertTrue(interpreter.user.notifications.filter(title="Institution payment received").exists())
        soon = self.balance_on(interpreter.user, entry.available_at - timedelta(minutes=1))
        self.assertEqual((soon["available"], soon["pending"]), (self.TRIAL_PAY, 6000))
        ready = self.balance_on(interpreter.user, entry.available_at)
        self.assertEqual((ready["available"], ready["pending"]), (self.TRIAL_PAY + 6000, 0))

    def test_an_older_unpaid_invoice_holds_the_earnings_back(self):
        subscription = self.on_plan()
        self.use_up_trial()
        older = services.issue_invoice(self.institution, [("Earlier minutes", 10, 400)])
        request, _ = self.session(self.staff, minutes=20)
        invoice, later = self.close_month(subscription)
        admin = make_user(User.Role.ADMIN)
        services.mark_paid(invoice, "FT1", admin, now=later)
        self.assertEqual(self.entry(request).status, WalletEntry.Status.PENDING)
        services.mark_paid(older, "FT2", admin, now=later)
        self.assertEqual(self.entry(request).status, WalletEntry.Status.COMPLETED)

    def test_a_month_within_the_included_minutes_is_released_when_it_closes(self):
        """Standard's fee paid for the month; next month's fee being unpaid does not hold this month back."""
        subscription = self.on_plan(self.standard)
        self.use_up_trial()
        request, _ = self.session(self.staff, minutes=20)
        invoice, _ = self.close_month(subscription)
        self.assertEqual(invoice.status, invoice.Status.ISSUED)  # next month's fee, not paid yet
        self.assertEqual(self.entry(request).status, WalletEntry.Status.COMPLETED)

    def test_the_free_trial_minutes_are_available_at_once_and_the_rest_waits(self):
        self.on_plan()
        request, interpreter = self.session(self.staff, minutes=25)
        charge = SessionCharge.objects.get(service_request=request)
        free, rest = charge.free_earning_entry, charge.earning_entry
        self.assertEqual((free.status, free.amount, free.available_at), (WalletEntry.Status.COMPLETED, 3000, None))
        self.assertEqual((rest.status, rest.amount), (WalletEntry.Status.PENDING, 15 * 300))
        money = wallet.balance(interpreter.user)
        self.assertEqual((money["available"], money["pending"]), (3000, 4500))

    def test_a_short_trial_call_is_all_available_at_once(self):
        self.on_plan()
        request, _ = self.session(self.staff, minutes=6)
        charge = SessionCharge.objects.get(service_request=request)
        self.assertIsNone(charge.earning_entry)
        self.assertEqual(charge.free_earning_entry.status, WalletEntry.Status.COMPLETED)

    def test_money_still_waiting_cannot_be_withdrawn(self):
        subscription = self.on_plan()
        self.use_up_trial()
        _, interpreter = self.session(self.staff, minutes=20)
        with self.assertRaises(wallet.InsufficientFunds):
            wallet.request_payout(interpreter.user, self.TRIAL_PAY + 1000, "0772000000", "mtn")
        invoice, later = self.close_month(subscription)
        services.mark_paid(invoice, "FT1", make_user(User.Role.ADMIN), now=later)
        with self.assertRaises(wallet.InsufficientFunds):  # paid for, but not 14 days after the call yet
            wallet.request_payout(interpreter.user, self.TRIAL_PAY + 1000, "0772000000", "mtn")
