"""A Deaf user's wallet: what My Payments shows, adding money, and withdrawing unused money."""

from django.test import override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from apps.billing.models import SessionCharge
from apps.wallet.models import WalletEntry
from apps.wallet.test_payments import session
from apps.wallet.test_wallet import entry, make_user

Status = SessionCharge.PaymentStatus


def make_charge(user, request, payment_status, amount=12000, **extra):
    return SessionCharge.objects.create(
        service_request=request,
        payer=SessionCharge.Payer.DEAF_USER,
        deaf_user=user,
        ended_at=request.ended_at,
        minutes=30,
        interpreter_rate=300,
        interpreter_earning=9000,
        amount_due=amount,
        payment_status=payment_status,
        **extra,
    )


class DeafBase(APITestCase):
    def setUp(self):
        self.irene = make_user("+256700000601", "Irene Test")
        self.joy = make_user("+256700000602", "Joy Interpreter", role="interpreter")
        self.client.force_authenticate(self.irene)


class PaymentRowsFromChargesTests(DeafBase):
    def data(self):
        response = self.client.get(reverse("wallet:payments"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data

    def test_a_paid_session_shows_what_was_taken_from_the_wallet(self):
        make_charge(self.irene, session(self.irene, 30), Status.PAID)
        data = self.data()
        row = data["history"][0]
        self.assertEqual(
            (row["status"], row["amount"], row["provider"]), ("successful", 12000, "")
        )
        self.assertEqual(data["summary"]["total_spent"], 12000)

    def test_a_free_trial_session_shows_its_free_minutes(self):
        make_charge(
            self.irene,
            session(self.irene, 4),
            Status.NOT_REQUIRED,
            amount=0,
            free_minutes=4,
        )
        row = self.data()["history"][0]
        self.assertEqual(
            (row["status"], row["amount"], row["free_minutes"]), ("free", 0, 4)
        )


class WalletInfoTests(DeafBase):
    def test_the_wallet_says_how_many_minutes_the_balance_pays_for(self):
        entry(self.irene, 12000)
        data = self.client.get(reverse("wallet:wallet")).data
        self.assertEqual(data["available"], 12000)
        self.assertEqual(data["minutes_available"], 30)
        self.assertEqual(data["rate_per_minute"], 400)
        self.assertEqual(data["minimum_to_start"], 6000)
        self.assertEqual((data["trial_calls_left"], data["free_minutes"]), (5, 10))

    def test_trial_calls_left_goes_down_as_they_are_used(self):
        make_charge(
            self.irene,
            session(self.irene, 4),
            Status.NOT_REQUIRED,
            amount=0,
            trial=True,
        )
        self.assertEqual(
            self.client.get(reverse("wallet:wallet")).data["trial_calls_left"], 4
        )


@override_settings(WALLET_PROVIDER="fake")
class TestProviderTopUpTests(DeafBase):
    """The test provider approves a top-up the first time it is asked about it: no money moves."""

    def topup(self, **body):
        data = {"amount": 20000, "network": "MTN", "phone_number": "0771234567"}
        data.update(body)
        return self.client.post(reverse("wallet:topup-create"), data, format="json")

    def test_a_top_up_is_credited_once_it_is_checked(self):
        created = self.topup()
        self.assertEqual(created.status_code, status.HTTP_201_CREATED)
        self.assertEqual(created.data["status"], "pending")
        self.assertEqual(self.client.get(reverse("wallet:wallet")).data["available"], 0)

        url = reverse("wallet:topup-detail", args=[created.data["reference"]])
        self.assertEqual(self.client.get(url).data["status"], "completed")
        self.client.get(url)  # asking again never credits twice
        self.assertEqual(
            self.client.get(reverse("wallet:wallet")).data["available"], 20000
        )

    def test_a_number_ending_0000_is_refused(self):
        created = self.topup(phone_number="0770000000")
        self.assertEqual(created.data["status"], "failed")
        self.assertEqual(self.client.get(reverse("wallet:wallet")).data["available"], 0)


class WithdrawTests(DeafBase):
    def withdraw(self, amount, **body):
        data = {"amount": amount, "network": "MTN", "phone_number": "0771234567"}
        data.update(body)
        return self.client.post(reverse("wallet:payout-create"), data, format="json")

    def test_a_deaf_user_can_withdraw_unused_money_and_it_is_held_at_once(self):
        entry(self.irene, 20000)
        response = self.withdraw(8000)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            (response.data["kind"], response.data["status"], response.data["amount"]),
            ("payout", "pending", -8000),
        )
        self.assertEqual(
            self.client.get(reverse("wallet:wallet")).data["available"], 12000
        )

    def test_they_cannot_withdraw_more_than_they_have(self):
        entry(self.irene, 5000)
        response = self.withdraw(8000)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            WalletEntry.objects.filter(kind=WalletEntry.Kind.PAYOUT).count(), 0
        )

    def test_a_rejected_withdrawal_gives_the_money_back(self):
        from apps.wallet import services

        entry(self.irene, 20000)
        payout = WalletEntry.objects.get(pk=self.withdraw(8000).data["id"])
        services.reject_payout(payout.pk)
        self.assertEqual(
            self.client.get(reverse("wallet:wallet")).data["available"], 20000
        )

    def test_an_interpreter_can_still_ask_for_a_payout(self):
        entry(self.joy, 30000, kind=WalletEntry.Kind.SESSION_EARNING)
        self.client.force_authenticate(self.joy)
        self.assertEqual(self.withdraw(10000).status_code, status.HTTP_201_CREATED)
