from unittest import mock

from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APITestCase

from apps.wallet import services
from apps.wallet.providers import PesapalProvider
from apps.wallet.test_wallet import make_user


def reply(body, code=200):
    return mock.Mock(status_code=code, json=mock.Mock(return_value=body))


@override_settings(
    WALLET_PROVIDER="pesapal",
    PESAPAL_CONSUMER_KEY="key",
    PESAPAL_CONSUMER_SECRET="secret",
    PESAPAL_IPN_ID="ipn-id",
)
class PesapalTests(APITestCase):
    def setUp(self):
        self.user = make_user("+256771234567", "Gordon Okello")
        self.order = {
            "order_tracking_id": "track-1",
            "redirect_url": "https://pay.example/1",
        }

    def start(self):
        with mock.patch(
            "requests.request", side_effect=[reply({"token": "t"}), reply(self.order)]
        ):
            return services.start_topup(self.user, 5000, "256771234567", "MTN")

    def notify(self, entry, status_code, amount=5000, reference=None):
        status = {
            "status_code": status_code,
            "amount": amount,
            "currency": "UGX",
            "merchant_reference": reference or entry.reference,
        }
        with mock.patch(
            "requests.request", side_effect=[reply({"token": "t"}), reply(status)]
        ):
            response = self.client.post(
                reverse("wallet:pesapal-ipn"),
                {
                    "OrderMerchantReference": entry.reference,
                    "OrderTrackingId": "track-1",
                },
                format="json",
            )
        entry.refresh_from_db()
        return response

    def test_start_saves_the_tracking_id_and_returns_the_payment_page(self):
        entry = self.start()
        self.assertEqual(entry.provider_ref, "track-1")
        self.assertEqual(entry.redirect_url, "https://pay.example/1")
        self.assertEqual(entry.status, "pending")

    def test_a_completed_payment_is_credited_once(self):
        entry = self.start()
        self.assertEqual(self.notify(entry, 1).data["status"], 200)
        self.notify(entry, 1)
        self.assertEqual(entry.status, "completed")
        self.assertEqual(services.balance(self.user)["available"], 5000)

    def test_unpaid_stays_pending_and_failed_is_not_credited(self):
        entry = self.start()
        self.notify(entry, 0)
        self.assertEqual(entry.status, "pending")
        self.notify(entry, 2)
        self.assertEqual(entry.status, "failed")
        self.assertEqual(services.balance(self.user)["available"], 0)

    def test_answer_about_another_order_is_not_credited(self):
        entry = self.start()
        self.assertEqual(self.notify(entry, 1, reference="other").data["status"], 500)
        self.assertEqual(entry.status, "pending")

    def test_off_until_keys_are_set(self):
        with override_settings(PESAPAL_IPN_ID=""):
            self.assertFalse(PesapalProvider().is_configured)
