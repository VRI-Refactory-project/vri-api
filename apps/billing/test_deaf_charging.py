"""A Deaf user's own session: priced at the Starter rate, collected, and the interpreter credited after."""

from django.test import override_settings
from django.utils import timezone

from apps.service_requests.test_offers import make_user
from apps.wallet.models import PaymentMethod, WalletEntry

from . import charging
from .models import SessionCharge
from .test_charging import ChargingBase, User
from .test_deaf_pricing import use_trial_calls

Status = SessionCharge.PaymentStatus


def add_number(user, phone="256771234567", accepted=True):
    return PaymentMethod.objects.create(
        user=user,
        network="MTN",
        phone_number=phone,
        is_selected=True,
        auto_charge_accepted_at=timezone.now() if accepted else None,
    )


@override_settings(SESSION_PAYMENT_PROVIDER="fake", BILLING_TRIAL_CALLS=5, BILLING_TRIAL_CALL_MINUTES=10)
class DeafChargingTests(ChargingBase):
    def setUp(self):
        super().setUp()
        self.irene = make_user(User.Role.DEAF_HOH)
        add_number(self.irene)

    def earned(self):
        return WalletEntry.objects.filter(user=self.interpreter.user, kind=WalletEntry.Kind.SESSION_EARNING)

    def test_a_trial_call_inside_10_minutes_is_free_and_the_interpreter_is_still_paid(self):
        request, _ = self.session(self.irene, minutes=4)
        charge = SessionCharge.objects.get(service_request=request)
        self.assertEqual(charge.payer, SessionCharge.Payer.DEAF_USER)
        self.assertEqual((charge.amount_due, charge.payment_status), (0, Status.NOT_REQUIRED))
        self.assertTrue(charge.trial)
        self.assertEqual(self.earned().get().amount, 4 * 300)
        self.assertEqual(charge.free_cost, 4 * 300)

    def test_30_minutes_is_charged_12000_and_then_the_interpreter_is_paid(self):
        use_trial_calls(self.irene)
        request, _ = self.session(self.irene, minutes=30)
        charge = SessionCharge.objects.get(service_request=request)
        self.assertEqual((charge.amount_due, charge.payment_status, charge.plan_rate), (12000, Status.PAID, 400))
        self.assertEqual((charge.interpreter_earning, charge.platform_fee), (9000, 3000))
        self.assertEqual(self.earned().get(service_request_id=request.pk).amount, 9000)
        self.assertIsNotNone(charge.paid_at)
        self.assertEqual(charge.payment_network, "MTN")

    def test_a_30_minute_trial_call_is_billed_for_20_minutes(self):
        request, _ = self.session(self.irene, minutes=30)
        charge = SessionCharge.objects.get(service_request=request)
        self.assertEqual((charge.free_minutes, charge.paid_minutes, charge.amount_due), (10, 20, 8000))
        self.assertEqual(charge.interpreter_earning, 9000)

    def test_a_declined_payment_leaves_the_charge_failed_and_the_interpreter_unpaid(self):
        user = make_user(User.Role.DEAF_HOH)
        add_number(user, phone="256770000000")
        use_trial_calls(user)
        request, _ = self.session(user, minutes=30)
        charge = SessionCharge.objects.get(service_request=request)
        self.assertEqual(charge.payment_status, Status.FAILED)
        self.assertFalse(self.earned().filter(service_request_id=request.pk).exists())

    def test_no_accepted_number_means_nothing_is_taken(self):
        user = make_user(User.Role.DEAF_HOH)
        add_number(user, accepted=False)
        use_trial_calls(user)
        request, _ = self.session(user, minutes=30)
        charge = SessionCharge.objects.get(service_request=request)
        self.assertEqual(charge.payment_status, Status.FAILED)
        self.assertFalse(self.earned().filter(service_request_id=request.pk).exists())

    @override_settings(SESSION_PAYMENT_PROVIDER="")
    def test_with_collecting_switched_off_the_charge_waits(self):
        use_trial_calls(self.irene)
        request, _ = self.session(self.irene, minutes=30)
        charge = SessionCharge.objects.get(service_request=request)
        self.assertEqual((charge.payment_status, charge.amount_due), (Status.PENDING, 12000))
        self.assertFalse(self.earned().filter(service_request_id=request.pk).exists())

    def test_a_failed_charge_can_be_collected_again_and_pays_the_interpreter_once(self):
        user = make_user(User.Role.DEAF_HOH)
        method = add_number(user, accepted=False)
        use_trial_calls(user)
        request, _ = self.session(user, minutes=30)
        method.auto_charge_accepted_at = timezone.now()
        method.save()
        charge = SessionCharge.objects.get(service_request=request)
        charging.collect(charge)
        charging.collect(charge)
        charge.refresh_from_db()
        self.assertEqual(charge.payment_status, Status.PAID)
        self.assertEqual(self.earned().filter(service_request_id=request.pk).count(), 1)
