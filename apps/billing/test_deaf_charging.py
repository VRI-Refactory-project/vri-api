"""A Deaf user's own call: the wallet gate, the charge taken from the wallet, the interpreter's pay, and the
call ending when the money runs out."""

import uuid
from datetime import timedelta

from django.test import override_settings
from django.utils import timezone

from apps.service_requests.models import ServiceRequest
from apps.service_requests.services import create_request
from apps.service_requests.test_offers import make_user
from apps.wallet import services as wallet
from apps.wallet.models import WalletEntry

from . import charging
from .limits import BillingBlocked, ensure_wallet_covers_a_call
from .models import SessionCharge
from .test_charging import ChargingBase, User
from .test_deaf_pricing import use_trial_calls

Status = SessionCharge.PaymentStatus


def fund(user, amount):
    """Money in the wallet, as a completed top-up."""
    return WalletEntry.objects.create(
        user=user,
        kind=WalletEntry.Kind.TOPUP,
        status=WalletEntry.Status.COMPLETED,
        amount=amount,
        reference=f"test-{uuid.uuid4().hex}",
        completed_at=timezone.now(),
    )


def available(user):
    return wallet.balance(user)["available"]


@override_settings(
    BILLING_TRIAL_CALLS=5,
    BILLING_TRIAL_CALL_MINUTES=10,
    INTERPRETER_RATE_PER_MINUTE=300,
)
class DeafBase(ChargingBase):
    def setUp(self):
        super().setUp()
        self.irene = make_user(User.Role.DEAF_HOH)

    def earned(self):
        return WalletEntry.objects.filter(
            user=self.interpreter.user, kind=WalletEntry.Kind.SESSION_EARNING
        )


class DeafChargingTests(DeafBase):
    def test_a_trial_call_inside_10_minutes_costs_nothing_and_the_interpreter_is_still_paid(
        self,
    ):
        request, _ = self.session(
            self.irene, minutes=4
        )  # an empty wallet is fine on a trial call
        charge = SessionCharge.objects.get(service_request=request)
        self.assertEqual(charge.payer, SessionCharge.Payer.DEAF_USER)
        self.assertEqual(
            (charge.amount_due, charge.payment_status), (0, Status.NOT_REQUIRED)
        )
        self.assertTrue(charge.trial)
        self.assertFalse(
            WalletEntry.objects.filter(kind=WalletEntry.Kind.SESSION_CHARGE).exists()
        )
        self.assertEqual(self.earned().get().amount, 4 * 300)
        self.assertEqual(charge.free_cost, 4 * 300)

    def test_a_30_minute_trial_call_is_billed_for_20_minutes_from_the_wallet(self):
        fund(self.irene, 10000)
        request, _ = self.session(self.irene, minutes=30)
        charge = SessionCharge.objects.get(service_request=request)
        self.assertEqual(
            (
                charge.free_minutes,
                charge.paid_minutes,
                charge.amount_due,
                charge.payment_status,
            ),
            (10, 20, 8000, Status.PAID),
        )
        self.assertEqual(available(self.irene), 2000)
        self.assertEqual(self.earned().get().amount, 9000)
        # Already paid from the wallet: credited at once, withdrawable 14 days after the call.
        earning = self.earned().get()
        self.assertEqual(earning.status, WalletEntry.Status.COMPLETED)
        self.assertEqual(earning.available_at, charge.ended_at + timedelta(days=14))
        self.assertEqual(wallet.balance(self.interpreter.user)["available"], 0)

    def test_after_the_trial_a_30_minute_call_is_12000_from_the_wallet(self):
        use_trial_calls(self.irene)
        fund(self.irene, 20000)
        request, _ = self.session(self.irene, minutes=30)
        charge = SessionCharge.objects.get(service_request=request)
        self.assertEqual(
            (charge.minutes, charge.amount_due, charge.payment_status),
            (30, 12000, Status.PAID),
        )
        self.assertEqual(
            (charge.interpreter_earning, charge.platform_fee), (9000, 3000)
        )
        self.assertEqual(self.earned().get(service_request_id=request.pk).amount, 9000)
        self.assertEqual(available(self.irene), 8000)
        self.assertIsNotNone(charge.paid_at)

    def test_a_partial_minute_is_rounded_up_to_the_next_minute(self):
        use_trial_calls(self.irene)
        fund(self.irene, 10000)
        request, _ = self.session(self.irene, minutes=10.5)
        charge = SessionCharge.objects.get(service_request=request)
        self.assertEqual((charge.minutes, charge.amount_due), (11, 4400))

    def test_an_emergency_costs_the_same(self):
        use_trial_calls(self.irene)
        fund(self.irene, 20000)
        request, _ = self.session(self.irene, minutes=30, emergency=True)
        self.assertEqual(
            SessionCharge.objects.get(service_request=request).amount_due, 12000
        )

    def test_a_call_that_ran_past_the_wallet_takes_what_is_there_and_the_interpreter_is_still_paid(
        self,
    ):
        use_trial_calls(self.irene)
        fund(self.irene, 6000)
        request, _ = self.session(self.irene, minutes=30)
        charge = SessionCharge.objects.get(service_request=request)
        self.assertEqual(charge.amount_due, 6000)
        self.assertIn("Short by UGX 6,000", charge.payment_message)
        self.assertEqual(available(self.irene), 0)  # never below zero
        self.assertEqual(self.earned().get(service_request_id=request.pk).amount, 9000)

    def test_money_held_for_a_withdrawal_cannot_be_spent_on_a_call(self):
        use_trial_calls(self.irene)
        fund(self.irene, 10000)
        wallet.request_payout(self.irene, 7000, "256771234567", "MTN")
        request, _ = self.session(self.irene, minutes=30, emergency=True)
        self.assertEqual(
            SessionCharge.objects.get(service_request=request).amount_due, 3000
        )

    def test_charging_twice_takes_the_money_once(self):
        use_trial_calls(self.irene)
        fund(self.irene, 20000)
        request, _ = self.session(self.irene, minutes=30)
        again = charging.charge_session(request)
        self.assertEqual(
            again.pk, SessionCharge.objects.get(service_request=request).pk
        )
        self.assertEqual(
            WalletEntry.objects.filter(kind=WalletEntry.Kind.SESSION_CHARGE).count(), 1
        )
        self.assertEqual(available(self.irene), 8000)


@override_settings(BILLING_TRIAL_CALLS=5, BILLING_TRIAL_CALL_MINUTES=10)
class WalletGateTests(DeafBase):
    def test_after_the_trial_a_call_needs_6000_in_the_wallet(self):
        use_trial_calls(self.irene)
        fund(self.irene, 5999)
        with self.assertRaises(BillingBlocked) as caught:
            create_request(requester=self.irene)
        self.assertEqual(caught.exception.code, "wallet_too_low")
        self.assertIn("6,000", caught.exception.message)
        fund(self.irene, 1)
        request, _ = create_request(requester=self.irene)
        self.assertIsNotNone(request.pk)

    def test_a_trial_call_needs_no_money(self):
        request, _ = create_request(requester=self.irene)
        self.assertIsNotNone(request.pk)

    def test_an_emergency_is_never_refused(self):
        use_trial_calls(self.irene)
        request, _ = create_request(
            requester=self.irene, priority=ServiceRequest.Priority.EMERGENCY
        )
        self.assertIsNotNone(request.pk)

    def test_a_booked_call_needs_the_minutes_that_were_picked(self):
        use_trial_calls(self.irene)
        fund(self.irene, 20000)
        with self.assertRaises(BillingBlocked):
            ensure_wallet_covers_a_call(
                self.irene, emergency=False, minutes=60
            )  # 24,000 needed
        fund(self.irene, 4000)
        ensure_wallet_covers_a_call(self.irene, emergency=False, minutes=60)

    def test_a_booked_call_of_under_15_minutes_still_needs_15(self):
        use_trial_calls(self.irene)
        fund(self.irene, 5000)
        with self.assertRaises(BillingBlocked):
            ensure_wallet_covers_a_call(self.irene, emergency=False, minutes=10)


class CallLimitTests(DeafBase):
    """A running call ends once its wallet can no longer pay for the next minute."""

    def end_out_of_money(self):
        with self.captureOnCommitCallbacks(execute=True):
            return charging.end_calls_out_of_money()

    def test_a_call_ends_when_the_wallet_runs_out(self):
        use_trial_calls(self.irene)
        fund(self.irene, 12000)  # 30 minutes
        request, _ = self.session(self.irene, minutes=29, end=False)
        self.assertEqual(self.end_out_of_money(), 0)
        ServiceRequest.objects.filter(pk=request.pk).update(
            assigned_at=timezone.now() - timedelta(minutes=30)
        )
        self.assertEqual(self.end_out_of_money(), 1)
        request.refresh_from_db()
        self.assertEqual(request.status, ServiceRequest.Status.COMPLETED)
        self.assertEqual(available(self.irene), 0)

    def test_a_trial_call_with_an_empty_wallet_ends_after_its_10_free_minutes(self):
        request, _ = self.session(self.irene, minutes=9, end=False)
        self.assertEqual(self.end_out_of_money(), 0)
        ServiceRequest.objects.filter(pk=request.pk).update(
            assigned_at=timezone.now() - timedelta(minutes=10)
        )
        self.assertEqual(self.end_out_of_money(), 1)

    def test_a_top_up_during_the_call_gives_it_more_time(self):
        use_trial_calls(self.irene)
        fund(self.irene, 12000)
        self.session(self.irene, minutes=30, end=False)
        fund(self.irene, 4000)  # ten more minutes
        self.assertEqual(self.end_out_of_money(), 0)

    def test_an_emergency_call_is_never_cut_off(self):
        use_trial_calls(self.irene)
        self.session(self.irene, minutes=500, emergency=True, end=False)
        self.assertEqual(self.end_out_of_money(), 0)

    def test_no_call_is_left_running_past_the_session_cap(self):
        use_trial_calls(self.irene)
        fund(self.irene, 1000000)
        request, _ = self.session(self.irene, minutes=479, end=False)
        self.assertEqual(self.end_out_of_money(), 0)
        ServiceRequest.objects.filter(pk=request.pk).update(
            assigned_at=timezone.now() - timedelta(minutes=481)
        )
        self.assertEqual(self.end_out_of_money(), 1)

    def test_an_institution_call_is_left_alone(self):
        self.session(self.staff, minutes=500, end=False)
        self.assertEqual(self.end_out_of_money(), 0)
