"""Booked calls and the wallet: booking is free, the money is needed when the call opens."""

from datetime import timedelta

from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from apps.billing.test_deaf_charging import fund
from apps.billing.test_deaf_pricing import use_trial_calls

from apps.institutions.models import InstitutionProfile, OrganisationType
from apps.service_requests.test_offers import make_user

from . import scheduling
from .test_scheduling import Booking, SchedulingBase, User, free_interpreter


@override_settings(
    BILLING_TRIAL_CALLS=5, BILLING_TRIAL_CALL_MINUTES=10, WALLET_MIN_START_MINUTES=15
)
class BookedCallWalletTests(SchedulingBase):
    def setUp(self):
        super().setUp()
        use_trial_calls(
            self.deaf, 5
        )  # the free trial is used up, so the wallet matters
        self.interpreter = free_interpreter(self.day)
        # A 45 minute booking costs 45 x 400 = UGX 18,000.
        self.booking = self.book(session_type="other", duration=45)
        scheduling.accept_offer(self.booking.pk, self.interpreter)
        self.booking.refresh_from_db()
        self.opens = self.booking.starts_at - scheduling.JOIN_EARLY
        self.soon = self.booking.starts_at - timedelta(minutes=15)

    def top_up_notes(self):
        return self.notes(self.deaf, title="Add money to your wallet")

    # --- booking is never blocked ---

    def test_booking_works_with_an_empty_wallet(self):
        second = self.book(
            session_type="other", duration=30, day=self.day + timedelta(days=1)
        )

        self.assertEqual(second.status, Booking.Status.PENDING)

    # --- the reminder ---

    def test_a_low_wallet_gets_a_top_up_reminder_with_the_start_reminder(self):
        sent = scheduling.send_due_reminders(now=self.soon)

        self.assertEqual(
            sent, 3
        )  # both people's "starts soon" reminder, plus the top-up one
        note = self.top_up_notes().get()
        self.assertIn("UGX 18,000", note.body)
        self.assertIn("will not open until your wallet is topped up", note.body)
        self.assertEqual(note.data["screen"], "payments")
        self.assertFalse(
            self.notes(self.interpreter.user, title="Add money to your wallet")
        )

    def test_the_top_up_reminder_goes_out_once(self):
        scheduling.send_due_reminders(now=self.soon)
        scheduling.send_due_reminders(now=self.soon + timedelta(minutes=2))

        self.assertEqual(self.top_up_notes().count(), 1)

    def test_no_top_up_reminder_when_the_wallet_covers_the_call(self):
        fund(self.deaf, 18_000)

        sent = scheduling.send_due_reminders(now=self.soon)

        self.assertEqual(sent, 2)
        self.assertFalse(self.top_up_notes())

    def test_no_top_up_reminder_for_a_free_trial_call(self):
        newcomer = make_user(self.deaf.Role.DEAF_HOH)
        later = self.day + timedelta(days=1)
        helper = free_interpreter(later)
        booking = self.book(by=newcomer, session_type="other", duration=30, day=later)
        scheduling.accept_offer(booking.pk, helper)
        booking.refresh_from_db()

        scheduling.send_due_reminders(now=booking.starts_at - timedelta(minutes=15))

        self.assertFalse(self.notes(newcomer, title="Add money to your wallet"))

    def test_an_institution_booking_is_not_checked_against_a_wallet(self):
        office = InstitutionProfile.objects.create(
            user=make_user(User.Role.INSTITUTION),
            organisation_name="Clinic",
            organisation_type=OrganisationType.HOSPITAL,
        )
        Booking.objects.filter(pk=self.booking.pk).update(institution=office)

        sent = scheduling.send_due_reminders(now=self.soon)

        self.assertEqual(sent, 2)
        self.assertFalse(self.top_up_notes())

    # --- opening the call ---

    def test_the_call_does_not_open_until_the_wallet_is_topped_up(self):
        with self.assertRaises(scheduling.WalletTooLow) as caught:
            scheduling.start_call(self.booking.pk, self.deaf, now=self.opens)

        self.assertIn("UGX 18,000", str(caught.exception))
        self.booking.refresh_from_db()
        self.assertIsNone(self.booking.service_request)

    def test_after_a_top_up_the_same_booking_opens(self):
        with self.assertRaises(scheduling.WalletTooLow):
            scheduling.start_call(self.booking.pk, self.deaf, now=self.opens)
        fund(self.deaf, 18_000)

        call = scheduling.start_call(self.booking.pk, self.deaf, now=self.opens)

        self.assertEqual(call.status, "ASSIGNED")

    def test_the_interpreter_is_told_to_wait_for_the_booker(self):
        with self.assertRaises(scheduling.WalletTooLow) as caught:
            scheduling.start_call(
                self.booking.pk, self.interpreter.user, now=self.opens
            )

        self.assertIn("person who booked", str(caught.exception))
        self.assertNotIn(
            "UGX", str(caught.exception)
        )  # the booker's money is not the interpreter's business

    def test_a_short_booking_still_needs_the_minimum_of_15_minutes(self):
        Booking.objects.filter(pk=self.booking.pk).update(duration=10)
        fund(self.deaf, 5_999)

        with self.assertRaises(scheduling.WalletTooLow):
            scheduling.start_call(self.booking.pk, self.deaf, now=self.opens)
        fund(self.deaf, 1)

        self.assertEqual(
            scheduling.start_call(self.booking.pk, self.deaf, now=self.opens).status,
            "ASSIGNED",
        )

    def test_the_api_answers_with_a_code_the_app_can_act_on(self):
        self.as_user(self.deaf)
        # Move the booking so the real clock is inside the join window.
        soon = timezone.localtime() + timedelta(minutes=5)
        Booking.objects.filter(pk=self.booking.pk).update(
            date=soon.date(), time=soon.time().replace(second=0, microsecond=0)
        )

        response = self.client.post(
            reverse("interpreters:booked-session-start", args=[self.booking.pk])
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["code"], "wallet_too_low")
        self.assertIn("UGX 18,000", response.data["detail"])

    def test_a_booker_with_free_trial_calls_left_is_never_blocked(self):
        newcomer = make_user(self.deaf.Role.DEAF_HOH)
        later = self.day + timedelta(days=1)
        helper = free_interpreter(later)
        booking = self.book(by=newcomer, session_type="other", duration=30, day=later)
        scheduling.accept_offer(booking.pk, helper)
        booking.refresh_from_db()

        call = scheduling.start_call(
            booking.pk, newcomer, now=booking.starts_at - scheduling.JOIN_EARLY
        )

        self.assertEqual(call.status, "ASSIGNED")

    # --- what the booker's list shows ---

    def test_the_bookers_list_carries_the_message_while_the_wallet_is_short(self):
        self.as_user(self.deaf)
        soon = timezone.localtime() + timedelta(hours=2)
        Booking.objects.filter(pk=self.booking.pk).update(
            date=soon.date(), time=soon.time().replace(second=0, microsecond=0)
        )

        item = self._list()[0]

        self.assertIn("UGX 18,000", item["wallet_message"])
        fund(self.deaf, 18_000)
        self.assertIsNone(self._list()[0]["wallet_message"])

    def _list(self):
        response = self.client.get(reverse("interpreters:booked-sessions"))
        self.assertEqual(response.status_code, 200, response.data)
        return (
            response.data["results"]
            if isinstance(response.data, dict)
            else response.data
        )
