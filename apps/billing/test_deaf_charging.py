"""A Deaf user's own session: priced by pricing.quote, collected, and the interpreter credited after."""

from django.test import override_settings
from django.utils import timezone

from apps.service_requests.test_offers import make_user
from apps.wallet.models import PaymentMethod, WalletEntry

from . import charging
from .models import SessionCharge
from .test_charging import ChargingBase, User

Status = SessionCharge.PaymentStatus


def add_number(user, phone="256771234567", accepted=True):
    return PaymentMethod.objects.create(
        user=user,
        network="MTN",
        phone_number=phone,
        is_selected=True,
        auto_charge_accepted_at=timezone.now() if accepted else None,
    )


@override_settings(SESSION_PAYMENT_PROVIDER="fake", BILLING_START_DATE="")
class DeafChargingTests(ChargingBase):
    def setUp(self):
        super().setUp()
        self.irene = make_user(User.Role.DEAF_HOH)
        add_number(self.irene)

    def earned(self):
        return WalletEntry.objects.filter(
            user=self.interpreter.user, kind=WalletEntry.Kind.SESSION_EARNING
        )

    def test_a_first_session_inside_5_minutes_is_free_and_the_interpreter_is_still_paid(
        self,
    ):
        request, _ = self.session(self.irene, minutes=4)
        charge = SessionCharge.objects.get(service_request=request)
        self.assertEqual(charge.payer, SessionCharge.Payer.DEAF_USER)
        self.assertEqual(
            (charge.amount_due, charge.payment_status), (0, Status.NOT_REQUIRED)
        )
        self.assertTrue(charge.first_session)
        self.assertEqual(self.earned().count(), 1)
        self.assertEqual(self.earned().get().amount, charge.interpreter_earning)
        self.assertGreater(charge.free_cost, 0)

    def test_a_later_30_minute_session_is_charged_48000_and_then_the_interpreter_is_paid(
        self,
    ):
        self.session(self.irene, minutes=3)  # the first session
        request, _ = self.session(self.irene, minutes=30)
        charge = SessionCharge.objects.get(service_request=request)
        self.assertEqual(
            (charge.amount_due, charge.payment_status), (48000, Status.PAID)
        )
        self.assertEqual(charge.interpreter_earning, 40000)
        self.assertEqual(charge.platform_fee, 8000)
        self.assertEqual(self.earned().get(service_request_id=request.pk).amount, 40000)
        self.assertIsNotNone(charge.paid_at)

    def test_a_first_30_minute_session_is_billed_for_25_minutes(self):
        request, _ = self.session(self.irene, minutes=30)
        charge = SessionCharge.objects.get(service_request=request)
        self.assertEqual((charge.free_minutes, charge.amount_due), (5, 42000))
        self.assertEqual(charge.interpreter_earning, 40000)

    def test_a_declined_payment_leaves_the_charge_failed_and_the_interpreter_unpaid(
        self,
    ):
        user = make_user(User.Role.DEAF_HOH)
        add_number(user, phone="256770000000")
        self.session(user, minutes=2)
        request, _ = self.session(user, minutes=30)
        charge = SessionCharge.objects.get(service_request=request)
        self.assertEqual(charge.payment_status, Status.FAILED)
        self.assertFalse(self.earned().filter(service_request_id=request.pk).exists())

    def test_no_accepted_number_means_nothing_is_taken(self):
        user = make_user(User.Role.DEAF_HOH)
        add_number(user, accepted=False)
        self.session(user, minutes=2)
        request, _ = self.session(user, minutes=30)
        charge = SessionCharge.objects.get(service_request=request)
        self.assertEqual(charge.payment_status, Status.FAILED)
        self.assertFalse(self.earned().filter(service_request_id=request.pk).exists())

    @override_settings(SESSION_PAYMENT_PROVIDER="")
    def test_with_collecting_switched_off_the_charge_waits(self):
        self.session(self.irene, minutes=2)
        request, _ = self.session(self.irene, minutes=30)
        charge = SessionCharge.objects.get(service_request=request)
        self.assertEqual(
            (charge.payment_status, charge.amount_due), (Status.PENDING, 48000)
        )
        self.assertFalse(self.earned().filter(service_request_id=request.pk).exists())

    def test_a_failed_charge_can_be_collected_again_and_pays_the_interpreter_once(self):
        user = make_user(User.Role.DEAF_HOH)
        method = add_number(user, accepted=False)
        self.session(user, minutes=2)
        request, _ = self.session(user, minutes=30)
        method.auto_charge_accepted_at = timezone.now()
        method.save()
        charge = SessionCharge.objects.get(service_request=request)
        charging.collect(charge)
        charging.collect(charge)
        charge.refresh_from_db()
        self.assertEqual(charge.payment_status, Status.PAID)
        self.assertEqual(self.earned().filter(service_request_id=request.pk).count(), 1)

    @override_settings(
        BILLING_START_DATE="2099-01-01", SUBSIDY_DISCOUNT_PERCENT=50, SUBSIDY_FREE_MINUTES_PER_MONTH=60
    )
    def test_an_eligible_user_uses_free_monthly_minutes_before_paying(self):
        self.session(self.irene, minutes=2)
        request, _ = self.session(
            self.irene, minutes=30
        )  # all inside the 60 free minutes
        charge = SessionCharge.objects.get(service_request=request)
        self.assertTrue(charge.eligible_for_subsidy)
        self.assertEqual((charge.subsidised_minutes, charge.amount_due), (30, 0))
        self.assertEqual(self.earned().get(service_request_id=request.pk).amount, 40000)
        self.assertEqual(
            charging.subsidy_minutes_left(self.irene, timezone.now()), 60 - 30
        )  # the free first session used none

    def test_an_emergency_costs_30_percent_more_rounded_up(self):
        self.session(self.irene, minutes=2)
        request, _ = self.session(self.irene, minutes=30, emergency=True)
        self.assertEqual(
            SessionCharge.objects.get(service_request=request).amount_due, 63000
        )
