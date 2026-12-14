"""The wallet: balances, mobile money top-ups, payouts, the provider and its webhook."""

from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from apps.notifications.models import Notification
from apps.wallet import services
from apps.wallet.models import WalletEntry
from apps.wallet.providers import (
    Charge,
    ProviderError,
    ProviderNotConfigured,
    Verification,
)

User = get_user_model()


def make_user(phone, name, role="deaf_hoh"):
    return User.objects.create_user(
        phone_number=phone,
        password="TestPassword123!",
        role=role,
        full_name=name,
        email=f"u{phone[-4:]}@example.com",
    )


def entry(user, amount, status=WalletEntry.Status.COMPLETED, kind=None, ref=None):
    kind = kind or (WalletEntry.Kind.TOPUP if amount > 0 else WalletEntry.Kind.PAYOUT)
    return WalletEntry.objects.create(
        user=user,
        kind=kind,
        status=status,
        amount=amount,
        reference=ref or f"t-{WalletEntry.objects.count()}",
    )


class FakeProvider:
    """Stands in for Pesapal: nothing here touches the network."""

    name = "pesapal"
    is_configured = True

    def __init__(self):
        self.charge = Charge("pending", provider_ref="777")
        self.verification = Verification("pending")
        self.charged = []
        self.verify_error = None

    def ensure_ready(self):
        pass

    def charge_mobile_money(self, reference, amount, phone, network, email, full_name):
        self.charged.append((reference, amount, phone, network, email, full_name))
        return self.charge

    def verify(self, reference):
        if self.verify_error:
            raise self.verify_error
        return self.verification


class WalletBase(APITestCase):
    def setUp(self):
        self.irene = make_user("+256700000501", "Irene Test")
        self.joy = make_user("+256700000502", "Joy Interpreter", role="interpreter")
        self.provider = FakeProvider()
        patcher = mock.patch(
            "apps.wallet.services.get_provider", return_value=self.provider
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        views_patcher = mock.patch(
            "apps.wallet.views.get_provider", return_value=self.provider
        )
        views_patcher.start()
        self.addCleanup(views_patcher.stop)
        self.client.force_authenticate(self.irene)

    def topup(self, **body):
        data = {"amount": 20000, "network": "MTN"}
        data.update(body)
        return self.client.post(reverse("wallet:topup-create"), data, format="json")

    def payout(self, **body):
        data = {"amount": 10000, "network": "AIRTEL"}
        data.update(body)
        return self.client.post(reverse("wallet:payout-create"), data, format="json")

    def webhook(self, reference):
        self.client.force_authenticate(None)
        return self.client.post(
            reverse("wallet:pesapal-ipn"),
            {"OrderMerchantReference": reference, "OrderTrackingId": "777"},
            format="json",
        )


class BalanceTests(TestCase):
    def setUp(self):
        self.user = make_user("+256700000503", "Balance Test")

    def test_a_new_wallet_is_empty(self):
        self.assertEqual(
            services.balance(self.user), {"available": 0, "pending": 0, "earned": 0}
        )

    def test_only_completed_entries_are_spendable(self):
        entry(self.user, 50000)
        entry(self.user, 7000, status=WalletEntry.Status.PENDING)
        entry(self.user, 9000, status=WalletEntry.Status.FAILED)

        self.assertEqual(
            services.balance(self.user),
            {"available": 50000, "pending": 7000, "earned": 50000},
        )

    def test_earned_counts_what_came_in_even_after_it_was_paid_out(self):
        entry(self.user, 50000)
        entry(self.user, 8000)
        entry(self.user, -20000)
        entry(self.user, -5000, status=WalletEntry.Status.PENDING)
        entry(self.user, 4000, status=WalletEntry.Status.PENDING)
        entry(self.user, 9000, status=WalletEntry.Status.FAILED)

        balance = services.balance(self.user)

        self.assertEqual(balance["earned"], 58000)
        self.assertEqual(balance["available"], 33000)

    def test_a_pending_payout_is_held_back_and_a_failed_one_is_not(self):
        entry(self.user, 50000)
        entry(self.user, -20000, status=WalletEntry.Status.PENDING)
        entry(self.user, -5000, status=WalletEntry.Status.FAILED)

        self.assertEqual(services.balance(self.user)["available"], 30000)

    def test_balances_are_separate_per_person(self):
        other = make_user("+256700000504", "Someone Else")
        entry(self.user, 1000)
        entry(other, 5000)

        self.assertEqual(services.balance(self.user)["available"], 1000)


class WalletViewTests(WalletBase):
    def test_shows_the_balance_and_recent_entries(self):
        entry(self.irene, 40000)
        entry(self.irene, 5000, status=WalletEntry.Status.PENDING)

        data = self.client.get(reverse("wallet:wallet")).data

        self.assertEqual(data["currency"], "UGX")
        self.assertEqual((data["available"], data["pending"]), (40000, 5000))
        self.assertEqual(data["earned"], 40000)
        self.assertTrue(data["payments_available"])
        self.assertEqual(len(data["transactions"]), 2)

    def test_says_when_payments_are_switched_off(self):
        self.provider.is_configured = False

        self.assertFalse(
            self.client.get(reverse("wallet:wallet")).data["payments_available"]
        )

    def test_phone_numbers_are_shown_as_last_four_digits_only(self):
        WalletEntry.objects.create(
            user=self.irene,
            kind=WalletEntry.Kind.TOPUP,
            amount=1000,
            reference="x1",
            phone_number="256772123456",
            network="MTN",
        )

        row = self.client.get(reverse("wallet:wallet")).data["transactions"][0]

        self.assertEqual(row["phone_ending"], "3456")
        self.assertNotIn("256772123456", str(row))

    def test_you_only_see_your_own_entries(self):
        entry(self.joy, 99000)

        self.assertEqual(self.client.get(reverse("wallet:wallet")).data["available"], 0)

    def test_institutions_and_signed_out_people_have_no_wallet(self):
        institution = make_user("+256700000505", "Org", role="institution")
        self.client.force_authenticate(institution)
        self.assertEqual(self.client.get(reverse("wallet:wallet")).status_code, 403)
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(reverse("wallet:wallet")).status_code, 401)


class TopUpTests(WalletBase):
    def test_starting_a_top_up_asks_the_phone_and_waits(self):
        response = self.topup()

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["status"], "pending")
        self.assertEqual(response.data["amount"], 20000)
        reference, amount, phone, network, email, name = self.provider.charged[0]
        self.assertEqual(
            (amount, phone, network, name),
            (20000, "256700000501", "MTN", "Irene Test"),
        )
        self.assertEqual(reference, response.data["reference"])
        self.assertEqual(services.balance(self.irene)["available"], 0)

    def test_a_pending_top_up_shows_as_incoming_not_spendable(self):
        self.topup()

        self.assertEqual(
            services.balance(self.irene),
            {"available": 0, "pending": 20000, "earned": 0},
        )

    def test_another_number_can_be_used(self):
        self.topup(phone_number="0772123456", network="AIRTEL")

        self.assertEqual(self.provider.charged[0][2:4], ("256772123456", "AIRTEL"))

    def test_bad_requests_are_refused_and_nothing_is_sent(self):
        for body in (
            {"amount": 10},  # below the minimum
            {"amount": 5_000_000},  # above the ceiling
            {"amount": 20000, "network": "ORANGE"},
            {"phone_number": "12"},
        ):
            self.assertEqual(self.topup(**body).status_code, 400, body)

        self.assertEqual(self.provider.charged, [])
        self.assertEqual(WalletEntry.objects.count(), 0)

    def test_a_refused_charge_is_recorded_as_failed(self):
        self.provider.charge = Charge("failed", message="Insufficient funds on phone")

        response = self.topup()

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["status"], "failed")
        self.assertIn("Insufficient", response.data["failure_reason"])
        self.assertEqual(
            services.balance(self.irene), {"available": 0, "pending": 0, "earned": 0}
        )

    def test_when_payments_are_off_nothing_is_saved(self):
        self.provider.ensure_ready = mock.Mock(side_effect=ProviderNotConfigured())

        response = self.topup()

        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(WalletEntry.objects.count(), 0)

    def test_when_the_provider_is_down_the_attempt_is_failed(self):
        self.provider.charge_mobile_money = mock.Mock(side_effect=ProviderError("down"))

        response = self.topup()

        self.assertEqual(response.status_code, status.HTTP_502_BAD_GATEWAY)
        self.assertEqual(WalletEntry.objects.get().status, WalletEntry.Status.FAILED)

    def test_only_deaf_users_can_top_up(self):
        self.client.force_authenticate(self.joy)

        self.assertEqual(self.topup().status_code, 403)


class SettleTests(WalletBase):
    def start(self, amount=20000):
        return WalletEntry.objects.get(
            reference=self.topup(amount=amount).data["reference"]
        )

    def paid(self, amount=20000, currency="UGX", ref="PP-1"):
        self.provider.verification = Verification(
            "successful", Decimal(amount), currency, ref
        )

    def poll(self, reference):
        return self.client.get(reverse("wallet:topup-detail", args=[reference]))

    def test_checking_a_paid_top_up_credits_the_wallet(self):
        started = self.start()
        self.paid()

        response = self.poll(started.reference)

        self.assertEqual(response.data["status"], "completed")
        self.assertEqual(
            services.balance(self.irene),
            {"available": 20000, "pending": 0, "earned": 20000},
        )
        self.assertEqual(WalletEntry.objects.get().provider_ref, "PP-1")

    def test_checking_one_still_waiting_changes_nothing(self):
        started = self.start()

        self.assertEqual(self.poll(started.reference).data["status"], "pending")

    def test_a_declined_payment_fails(self):
        started = self.start()
        self.provider.verification = Verification("failed")

        self.assertEqual(self.poll(started.reference).data["status"], "failed")
        self.assertEqual(
            services.balance(self.irene), {"available": 0, "pending": 0, "earned": 0}
        )

    def test_checking_twice_credits_once(self):
        started = self.start()
        self.paid()

        self.poll(started.reference)
        self.poll(started.reference)

        self.assertEqual(services.balance(self.irene)["available"], 20000)
        self.assertEqual(Notification.objects.filter(user=self.irene).count(), 1)

    def test_a_payment_of_the_wrong_amount_or_currency_is_not_credited(self):
        started = self.start()
        self.paid(amount=100)

        self.assertEqual(self.poll(started.reference).data["status"], "failed")
        wrong_currency = self.start()
        self.paid(currency="USD")
        self.assertEqual(self.poll(wrong_currency.reference).data["status"], "failed")
        self.assertEqual(services.balance(self.irene)["available"], 0)

    def test_paying_more_than_asked_credits_only_what_was_asked(self):
        started = self.start()
        self.paid(amount=25000)

        self.poll(started.reference)

        self.assertEqual(services.balance(self.irene)["available"], 20000)

    def test_a_provider_outage_while_checking_leaves_it_waiting(self):
        started = self.start()
        self.provider.verify_error = ProviderError("down")

        response = self.poll(started.reference)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], "pending")

    def test_you_cannot_check_someone_elses_top_up(self):
        started = self.start()
        self.client.force_authenticate(make_user("+256700000506", "Other Deaf"))

        self.assertEqual(self.poll(started.reference).status_code, 404)

    def test_a_top_up_is_announced_to_the_person(self):
        started = self.start()
        self.paid()
        self.poll(started.reference)

        note = Notification.objects.get(user=self.irene)
        self.assertEqual(note.title, "Top-up received")
        self.assertIn("20,000", note.body)


class WebhookTests(WalletBase):
    def setUp(self):
        super().setUp()
        self.reference = self.topup().data["reference"]

    def test_a_genuine_webhook_credits_the_wallet(self):
        self.provider.verification = Verification(
            "successful", Decimal(20000), "UGX", "9"
        )

        response = self.webhook(self.reference)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(services.balance(self.irene)["available"], 20000)

    def test_the_same_webhook_twice_pays_once(self):
        self.provider.verification = Verification(
            "successful", Decimal(20000), "UGX", "9"
        )

        self.webhook(self.reference)
        self.webhook(self.reference)

        self.assertEqual(services.balance(self.irene)["available"], 20000)

    def test_we_check_with_the_provider_not_the_webhook_body(self):
        # The body claims success, but the provider says it is still waiting.
        self.client.force_authenticate(None)
        response = self.client.post(
            reverse("wallet:pesapal-ipn"),
            {"OrderMerchantReference": self.reference, "status_code": 1},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(services.balance(self.irene)["available"], 0)

    def test_an_unknown_reference_is_acknowledged_and_ignored(self):
        self.assertEqual(self.webhook("someone-elses-ref").status_code, 200)

    def test_a_provider_outage_asks_for_a_retry(self):
        self.provider.verify_error = ProviderError("down")

        self.assertEqual(self.webhook(self.reference).data["status"], 500)

    def test_garbage_bodies_are_harmless(self):
        self.client.force_authenticate(None)
        for body in ([], {"data": "x"}, {}):
            response = self.client.post(
                reverse("wallet:pesapal-ipn"), body, format="json"
            )
            self.assertEqual(response.status_code, 200)


class PayoutTests(WalletBase):
    def setUp(self):
        super().setUp()
        entry(self.joy, 50000, kind=WalletEntry.Kind.SESSION_EARNING)
        self.client.force_authenticate(self.joy)

    def test_a_payout_is_held_back_straight_away(self):
        response = self.payout(amount=30000)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["status"], "pending")
        self.assertEqual(response.data["amount"], -30000)
        self.assertEqual(services.balance(self.joy)["available"], 20000)
        self.assertEqual(
            WalletEntry.objects.get(reference=response.data["reference"]).network,
            "AIRTEL",
        )

    def test_you_cannot_pay_out_more_than_you_have(self):
        self.assertEqual(self.payout(amount=60000).status_code, 400)
        self.payout(amount=40000)
        self.assertEqual(self.payout(amount=20000).status_code, 400)  # only 10,000 left

        self.assertEqual(services.balance(self.joy)["available"], 10000)

    def test_a_deaf_user_can_ask_for_a_payout_but_only_of_money_they_have(self):
        self.client.force_authenticate(self.irene)

        self.assertEqual(
            self.payout().status_code, 400
        )  # nothing in the wallet to pay out

    def test_other_people_cannot_ask_for_a_payout(self):
        self.client.force_authenticate(None)

        self.assertIn(self.payout().status_code, (401, 403))

    def test_the_smallest_amount_is_enforced(self):
        self.assertEqual(self.payout(amount=100).status_code, 400)

    def test_marking_it_paid_completes_it_and_tells_the_interpreter(self):
        payout = WalletEntry.objects.get(
            reference=self.payout(amount=30000).data["reference"]
        )

        services.complete_payout(payout.pk, provider_ref="BANK-1")

        payout.refresh_from_db()
        self.assertEqual(payout.status, WalletEntry.Status.COMPLETED)
        self.assertEqual(services.balance(self.joy)["available"], 20000)
        self.assertEqual(Notification.objects.get(user=self.joy).title, "Payout sent")

    def test_rejecting_it_gives_the_money_back(self):
        payout = WalletEntry.objects.get(
            reference=self.payout(amount=30000).data["reference"]
        )

        services.reject_payout(payout.pk, "Wrong number")

        self.assertEqual(services.balance(self.joy)["available"], 50000)
        self.assertEqual(
            Notification.objects.get(user=self.joy).title, "Payout not sent"
        )

    def test_a_settled_payout_cannot_be_settled_again(self):
        payout = WalletEntry.objects.get(
            reference=self.payout(amount=30000).data["reference"]
        )
        services.complete_payout(payout.pk)

        self.assertIsNone(services.reject_payout(payout.pk))
        self.assertIsNone(services.complete_payout(payout.pk))
        self.assertEqual(services.balance(self.joy)["available"], 20000)


class LedgerRuleTests(TestCase):
    def test_a_zero_entry_is_refused(self):
        from django.db import IntegrityError, transaction

        user = make_user("+256700000507", "Zero Test")
        with self.assertRaises(IntegrityError), transaction.atomic():
            entry(user, 0, kind=WalletEntry.Kind.ADJUSTMENT)
