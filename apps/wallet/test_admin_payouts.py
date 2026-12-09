"""The administrator's payouts page: see waiting payout requests, mark them sent, or reject them."""

from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from apps.audit.models import AuditLog
from apps.notifications.models import Notification
from apps.wallet import services
from apps.wallet.models import WalletEntry
from apps.wallet.test_wallet import entry, make_user

User = get_user_model()


class AdminPayoutTests(APITestCase):
    def setUp(self):
        self.admin = make_user("0700000001", "Ada Admin", role=User.Role.ADMIN)
        self.joy = make_user("0700000002", "Joy Interpreter", role=User.Role.INTERPRETER)
        self.sam = make_user("0700000003", "Sam Interpreter", role=User.Role.INTERPRETER)
        entry(self.joy, 100000, kind=WalletEntry.Kind.SESSION_EARNING)
        entry(self.sam, 40000, kind=WalletEntry.Kind.SESSION_EARNING)
        self.first = services.request_payout(self.joy, 30000, "256771234567", "MTN")
        self.second = services.request_payout(self.sam, 20000, "256751234567", "AIRTEL")
        self.client.force_authenticate(self.admin)

    def listing(self, **params):
        return self.client.get(reverse("administration:admin-payouts"), params)

    def settle(self, name, payout, **body):
        if name == "complete":
            body.setdefault("sent_from", "bank")  # which of SignConnect's accounts it was sent from (Batch B)
        return self.client.post(
            reverse(f"administration:admin-payout-{name}", args=[payout.pk]), body, format="json"
        )

    def test_only_administrators_may_see_or_settle_payouts(self):
        self.client.force_authenticate(self.joy)
        self.assertEqual(self.listing().status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.settle("complete", self.first).status_code, status.HTTP_403_FORBIDDEN)
        self.client.force_authenticate(None)
        self.assertEqual(self.listing().status_code, status.HTTP_401_UNAUTHORIZED)

    def test_the_waiting_requests_are_listed_oldest_first_with_the_number_to_pay(self):
        data = self.listing().data

        self.assertEqual(data["summary"], {"pending_count": 2, "pending_amount": 50000})
        self.assertEqual([r["id"] for r in data["results"]], [self.first.pk, self.second.pk])
        row = data["results"][0]
        self.assertEqual(row["interpreter_name"], "Joy Interpreter")
        self.assertEqual((row["amount"], row["network"], row["phone_number"]), (30000, "MTN", "256771234567"))
        self.assertEqual(row["status"], "pending")

    def test_only_payouts_are_listed(self):
        self.assertEqual(len(self.listing(status="all").data["results"]), 2)  # not the earnings or top-ups

    def test_filtering_by_status(self):
        self.settle("complete", self.first)

        self.assertEqual([r["id"] for r in self.listing().data["results"]], [self.second.pk])
        self.assertEqual([r["id"] for r in self.listing(status="completed").data["results"]], [self.first.pk])
        self.assertEqual(self.listing(status="failed").data["results"], [])
        self.assertEqual(self.listing(status="nonsense").status_code, status.HTTP_400_BAD_REQUEST)

    def test_marking_a_payout_sent_settles_it_tells_the_interpreter_and_is_audited(self):
        response = self.settle("complete", self.first, provider_ref="MTN-778899")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            (response.data["status"], response.data["provider_ref"]), ("completed", "MTN-778899")
        )
        self.assertIsNotNone(response.data["settled_at"])
        self.assertEqual(services.balance(self.joy)["available"], 70000)
        self.assertTrue(Notification.objects.filter(user=self.joy, title="Payout sent").exists())
        log = AuditLog.objects.get(event=AuditLog.Event.PAYOUT_SENT)
        self.assertEqual((log.user, log.target_user), (self.admin, self.joy))
        self.assertEqual(log.details["amount"], 30000)

    def test_rejecting_a_payout_puts_the_money_back(self):
        self.assertEqual(services.balance(self.sam)["available"], 20000)

        response = self.settle("reject", self.second, reason="Number not registered")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            (response.data["status"], response.data["failure_reason"]), ("failed", "Number not registered")
        )
        self.assertEqual(services.balance(self.sam)["available"], 40000)
        self.assertTrue(Notification.objects.filter(user=self.sam, title="Payout not sent").exists())
        self.assertTrue(AuditLog.objects.filter(event=AuditLog.Event.PAYOUT_REJECTED).exists())

    def test_a_payout_cannot_be_settled_twice(self):
        self.settle("complete", self.first)

        for name in ("complete", "reject"):
            response = self.settle(name, self.first)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(AuditLog.objects.filter(event=AuditLog.Event.PAYOUT_REJECTED).count(), 0)
        self.assertEqual(services.balance(self.joy)["available"], 70000)  # still paid out once

    def test_something_that_is_not_a_payout_is_not_found(self):
        earning = WalletEntry.objects.filter(kind=WalletEntry.Kind.SESSION_EARNING).first()
        response = self.client.post(
            reverse("administration:admin-payout-complete", args=[earning.pk]), {}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
