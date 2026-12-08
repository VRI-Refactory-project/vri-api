"""My Payments: saved mobile money numbers, and the history and totals of what sessions cost."""

from datetime import timedelta

from django.urls import reverse
from django.utils import timezone
from rest_framework import status

from apps.service_requests.models import ServiceRequest
from apps.wallet.models import PaymentMethod, WalletEntry
from apps.wallet.test_wallet import WalletBase, make_user


def session(user, minutes, description="", ended=None, category="GENERAL"):
    """A completed session that lasted `minutes`, ending now unless told otherwise."""
    ended = ended or timezone.now()
    return ServiceRequest.objects.create(
        requester=user,
        status=ServiceRequest.Status.COMPLETED,
        specialisation_required=category,
        description=description,
        assigned_at=ended - timedelta(minutes=minutes),
        ended_at=ended,
    )


def billed(user, request, amount, status_="paid", network="MTN"):
    """The billing charge for a Deaf user's own session (apps/billing/charging.py)."""
    from apps.billing.models import SessionCharge

    return SessionCharge.objects.create(
        service_request=request,
        payer=SessionCharge.Payer.DEAF_USER,
        deaf_user=user,
        ended_at=request.ended_at,
        minutes=10,
        amount_due=amount,
        payment_status=status_,
        payment_network=network,
        interpreter_rate=300,
    )


def charge(user, request, amount, status_=WalletEntry.Status.COMPLETED, network="MTN"):
    return WalletEntry.objects.create(
        user=user,
        kind=WalletEntry.Kind.SESSION_CHARGE,
        status=status_,
        amount=-amount,
        reference=f"charge-{WalletEntry.objects.count()}",
        network=network,
        service_request=request,
    )


class PaymentMethodTests(WalletBase):
    def save(self, phone="0771234482", network="MTN", **extra):
        return self.client.post(
            reverse("wallet:method-list"),
            {"network": network, "phone_number": phone, **extra},
            format="json",
        )

    def test_a_new_person_has_no_saved_numbers(self):
        response = self.client.get(reverse("wallet:method-list"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, [])

    def test_the_first_number_is_selected_and_the_next_is_not(self):
        first = self.save()
        second = self.save("0701234914", "AIRTEL")
        self.assertEqual(first.status_code, status.HTTP_201_CREATED)
        self.assertTrue(first.data["is_selected"])
        self.assertFalse(second.data["is_selected"])

    def test_the_number_is_only_shown_masked(self):
        response = self.save()
        self.assertEqual(response.data["phone_masked"], "+256 77• ••• 482")
        self.assertNotIn("phone_number", response.data)
        self.assertNotIn(
            "256771234482", str(self.client.get(reverse("wallet:method-list")).data)
        )

    def test_selecting_one_unselects_the_other(self):
        self.save()
        second = self.save("0701234914", "AIRTEL")
        response = self.client.patch(
            reverse("wallet:method-detail", args=[second.data["id"]]),
            {"is_selected": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        selected = PaymentMethod.objects.filter(user=self.irene, is_selected=True)
        self.assertEqual([m.network for m in selected], ["AIRTEL"])

    def test_you_cannot_unselect_the_only_selected_number(self):
        first = self.save()
        response = self.client.patch(
            reverse("wallet:method-detail", args=[first.data["id"]]),
            {"is_selected": False},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(PaymentMethod.objects.get(pk=first.data["id"]).is_selected)

    def test_a_number_can_be_edited(self):
        first = self.save()
        response = self.client.patch(
            reverse("wallet:method-detail", args=[first.data["id"]]),
            {"phone_number": "0779999111", "network": "AIRTEL"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        method = PaymentMethod.objects.get(pk=first.data["id"])
        self.assertEqual(
            (method.network, method.phone_number), ("AIRTEL", "256779999111")
        )

    def test_deleting_the_selected_number_selects_the_next(self):
        first = self.save()
        self.save("0701234914", "AIRTEL")
        response = self.client.delete(
            reverse("wallet:method-detail", args=[first.data["id"]])
        )
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        left = PaymentMethod.objects.get(user=self.irene)
        self.assertTrue(left.is_selected)

    def test_the_same_number_cannot_be_saved_twice(self):
        self.save()
        response = self.save("+256771234482")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("phone_number", response.data)

    def test_a_bad_number_or_network_is_refused(self):
        self.assertEqual(self.save("123").status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self.save(network="VISA").status_code, status.HTTP_400_BAD_REQUEST
        )
        self.assertEqual(PaymentMethod.objects.count(), 0)

    def test_you_only_reach_your_own_numbers(self):
        other = make_user("+256700000503", "Other Deaf")
        theirs = PaymentMethod.objects.create(
            user=other, network="MTN", phone_number="256771111222", is_selected=True
        )
        self.assertEqual(self.client.get(reverse("wallet:method-list")).data, [])
        url = reverse("wallet:method-detail", args=[theirs.pk])
        self.assertEqual(
            self.client.patch(url, {"network": "AIRTEL"}, format="json").status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(self.client.delete(url).status_code, status.HTTP_404_NOT_FOUND)

    def test_only_deaf_users_have_payment_methods(self):
        self.client.force_authenticate(self.joy)
        self.assertEqual(
            self.client.get(reverse("wallet:method-list")).status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.client.force_authenticate(None)
        self.assertEqual(
            self.client.get(reverse("wallet:method-list")).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )


class PaymentHistoryTests(WalletBase):
    def get(self):
        response = self.client.get(reverse("wallet:payments"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data

    def only_row(self):
        return self.get()["history"][0]

    def test_with_no_sessions_everything_is_zero(self):
        data = self.get()
        self.assertEqual(data["history"], [])
        self.assertEqual((data["free_minutes"], data["trial_calls_left"], data["rate_per_minute"]), (10, 5, 400))
        self.assertEqual(
            data["summary"],
            {
                "total_spent": 0,
                "spent_this_month": 0,
                "completed_sessions": 0,
                "by_category": [],
            },
        )

    def test_a_free_trial_call_shows_as_free(self):
        billed(self.irene, session(self.irene, 4, "University Lecture Relay"), 0, "not_required", network="")
        row = self.only_row()
        self.assertEqual(
            (row["status"], row["amount"], row["duration_minutes"], row["provider"]),
            ("free", 0, 4, ""),
        )
        self.assertEqual(row["description"], "University Lecture Relay")

    def test_a_short_session_with_no_charge_is_unbilled_not_free(self):
        session(self.irene, 4)
        row = self.only_row()
        self.assertEqual((row["status"], row["amount"]), ("unbilled", None))

    def test_a_paid_billing_charge_is_successful_and_counted(self):
        billed(self.irene, session(self.irene, 30), 12000, network="AIRTEL")
        data = self.get()
        row = data["history"][0]
        self.assertEqual((row["status"], row["amount"], row["provider"]), ("successful", 12000, "AIRTEL"))
        self.assertEqual(data["summary"]["total_spent"], 12000)

    def test_billing_charges_waiting_or_declined_show_so(self):
        billed(self.irene, session(self.irene, 30), 12000, "pending")
        billed(self.irene, session(self.irene, 20, ended=timezone.now() - timedelta(hours=1)), 8000, "failed")
        statuses = {r["duration_minutes"]: (r["status"], r["amount"]) for r in self.get()["history"]}
        self.assertEqual(statuses, {30: ("pending", 12000), 20: ("failed", 8000)})
        self.assertEqual(self.get()["summary"]["total_spent"], 0)

    def test_a_paid_charge_shows_as_successful_with_its_network(self):
        charge(self.irene, session(self.irene, 25, "Medical Consultation"), 25000)
        row = self.only_row()
        self.assertEqual(
            (row["status"], row["amount"], row["provider"]),
            ("successful", 25000, "MTN"),
        )

    def test_a_refused_charge_shows_as_failed_and_is_not_counted_as_spent(self):
        charge(
            self.irene,
            session(self.irene, 12),
            10000,
            WalletEntry.Status.FAILED,
            "AIRTEL",
        )
        data = self.get()
        self.assertEqual(data["history"][0]["status"], "failed")
        self.assertEqual(data["summary"]["total_spent"], 0)

    def test_a_charge_waiting_for_the_phone_shows_as_pending(self):
        charge(self.irene, session(self.irene, 12), 10000, WalletEntry.Status.PENDING)
        self.assertEqual(self.only_row()["status"], "pending")

    def test_a_retry_that_worked_wins_over_the_failed_attempt(self):
        request = session(self.irene, 12)
        charge(self.irene, request, 10000, WalletEntry.Status.FAILED)
        charge(self.irene, request, 10000, WalletEntry.Status.COMPLETED)
        data = self.get()
        self.assertEqual(len(data["history"]), 1)
        self.assertEqual(data["history"][0]["status"], "successful")

    def test_a_charge_given_back_shows_as_refunded_and_is_not_counted_as_spent(self):
        request = session(self.irene, 12)
        charge(self.irene, request, 10000)
        WalletEntry.objects.create(
            user=self.irene,
            kind=WalletEntry.Kind.ADJUSTMENT,
            status=WalletEntry.Status.COMPLETED,
            amount=10000,
            reference="refund-1",
            service_request=request,
        )
        data = self.get()
        self.assertEqual(data["history"][0]["status"], "refunded")
        self.assertEqual(data["summary"]["total_spent"], 0)

    def test_totals_count_only_what_was_paid(self):
        now = timezone.now()
        charge(self.irene, session(self.irene, 25, ended=now), 25000)
        charge(
            self.irene,
            session(self.irene, 18, ended=now - timedelta(minutes=30)),
            15000,
            network="AIRTEL",
        )
        old = now - timedelta(days=70)
        charge(self.irene, session(self.irene, 30, ended=old), 30000)
        session(self.irene, 3, ended=now - timedelta(hours=1))
        summary = self.get()["summary"]
        self.assertEqual(summary["total_spent"], 70000)
        self.assertEqual(summary["spent_this_month"], 40000)
        self.assertEqual(summary["completed_sessions"], 4)

    def test_this_months_money_is_split_by_kind_of_session_biggest_first(self):
        now = timezone.now()
        charge(
            self.irene, session(self.irene, 25, ended=now, category="MEDICAL"), 25000
        )
        charge(
            self.irene,
            session(self.irene, 20, ended=now - timedelta(hours=2), category="MEDICAL"),
            15000,
        )
        charge(
            self.irene,
            session(self.irene, 18, ended=now - timedelta(hours=3), category="LEGAL"),
            30000,
        )
        # Not this month, not paid, and unbilled: none of these belong in the split.
        old = now - timedelta(days=70)
        charge(self.irene, session(self.irene, 30, ended=old, category="OTHER"), 9000)
        charge(
            self.irene,
            session(self.irene, 12, ended=now, category="OTHER"),
            9000,
            WalletEntry.Status.FAILED,
        )
        session(self.irene, 3, ended=now, category="GENERAL")
        self.assertEqual(
            self.get()["summary"]["by_category"],
            [
                {"category": "MEDICAL", "label": "Medical", "amount": 40000},
                {"category": "LEGAL", "label": "Legal", "amount": 30000},
            ],
        )

    def test_each_row_says_what_kind_of_session_it_was(self):
        session(self.irene, 3, category="LEGAL")
        row = self.only_row()
        self.assertEqual((row["category"], row["category_label"]), ("LEGAL", "Legal"))

    def test_newest_session_comes_first(self):
        now = timezone.now()
        session(self.irene, 3, "Older", ended=now - timedelta(days=2))
        session(self.irene, 3, "Newer", ended=now)
        self.assertEqual(
            [r["description"] for r in self.get()["history"]], ["Newer", "Older"]
        )

    def test_a_session_with_no_description_is_named_after_its_kind(self):
        session(self.irene, 3)
        self.assertEqual(self.only_row()["description"], "General interpretation")

    def test_only_completed_sessions_of_this_person_are_shown(self):
        other = make_user("+256700000503", "Other Deaf")
        session(other, 3, "Not mine")
        ServiceRequest.objects.create(
            requester=self.irene, status=ServiceRequest.Status.CANCELLED
        )
        self.assertEqual(self.get()["history"], [])

    def test_only_deaf_users_have_payments(self):
        self.client.force_authenticate(self.joy)
        self.assertEqual(
            self.client.get(reverse("wallet:payments")).status_code,
            status.HTTP_403_FORBIDDEN,
        )
