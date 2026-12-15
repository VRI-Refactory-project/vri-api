"""Card G: one-off bookings from the landing page, for organisations without an account: request; an admin
accepts (the session is booked and one email carries the invoice PDF and the booking link) or declines; the
interpreter's name, the receipt and the day-before reminder are emailed; the link opens the call once the
invoice is paid; the booked minutes are never charged again."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status

from apps.audit.models import AuditLog
from apps.institutions.models import InstitutionStatus
from apps.interpreters import scheduling
from apps.interpreters.models import ScheduledSession
from apps.service_requests.models import ServiceRequest
from apps.service_requests.test_offers import make_user
from apps.wallet.models import WalletEntry

from . import charging, one_off, services
from .models import Invoice, OneOffBooking
from .test_charging import ChargingBase

User = get_user_model()


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class OneOffBase(ChargingBase):
    def setUp(self):
        super().setUp()
        cache.clear()  # the form's rate limit (10 an hour) is kept in the cache
        self.ops = make_user(User.Role.ADMIN)
        self.day = timezone.localdate() + timedelta(days=5)

    def form(self, **over):
        data = {
            "organisation_name": "Kampala Legal Aid",
            "tin": "1012345678",
            "contact_name": "Ruth Nambi",
            "email": "ruth@legalaid.test",
            "phone": "0772555111",
            "date": self.day.isoformat(),
            "time": "10:00",
            "duration": 60,
            "session_type": "legal",
            "note": "Client hearing",
        }
        data.update(over)
        return data

    def ask(self, **over):
        self.client.force_authenticate(None)
        return self.client.post(reverse("billing-one-off-request"), self.form(**over), format="json")

    def booking(self, **over):
        response = self.ask(**over)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        return OneOffBooking.objects.get(pk=response.data["id"])

    def accept(self, booking):
        self.client.force_authenticate(self.ops)
        return self.client.post(reverse("billing-admin-one-off-accept", args=[booking.pk]))


class RequestTests(OneOffBase):
    def test_the_form_shows_the_starter_price_without_signing_in(self):
        self.client.force_authenticate(None)
        data = self.client.get(reverse("billing-one-off-rate")).data
        self.assertEqual(data["rate"], 400)
        self.assertIn(480, data["durations"])
        self.assertIn({"value": "legal", "label": "Legal / Court"}, data["session_types"])

    def test_a_request_is_priced_saved_acknowledged_and_admins_told(self):
        response = self.ask()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["price"], 60 * 400)
        booking = OneOffBooking.objects.get()
        self.assertEqual((booking.status, booking.phone), (OneOffBooking.Status.REQUESTED, "256772555111"))
        self.assertTrue(self.ops.notifications.filter(title="New one-off booking request").exists())
        self.assertEqual(mail.outbox[-1].to, ["ruth@legalaid.test"])
        self.assertIn("UGX 24,000", mail.outbox[-1].body)

    def test_a_request_must_be_in_the_future_with_a_known_length_and_a_real_number(self):
        yesterday = (timezone.localdate() - timedelta(days=1)).isoformat()
        self.assertEqual(self.ask(date=yesterday).status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.ask(duration=45).status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.ask(phone="12").status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.ask(organisation_name="  ").status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(OneOffBooking.objects.exists())


class ThrottleTests(OneOffBase):
    def test_the_form_is_rate_limited(self):
        for _ in range(10):
            self.assertEqual(self.ask().status_code, status.HTTP_201_CREATED)
        self.assertEqual(self.ask().status_code, status.HTTP_429_TOO_MANY_REQUESTS)


def to_them(address="ruth@legalaid.test"):
    return [m for m in mail.outbox if address in m.to]


class ReviewTests(OneOffBase):
    def test_accepting_books_the_session_and_sends_one_email_with_the_invoice_and_the_link(self):
        booking = self.booking()
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.accept(booking)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        booking.refresh_from_db()
        self.assertEqual(booking.status, OneOffBooking.Status.ACCEPTED)
        self.assertTrue(booking.access_code)
        self.assertTrue(response.data["link"].endswith(f"/booking/{booking.access_code}"))
        institution = booking.institution
        self.assertEqual((institution.organisation_name, institution.status),
                         ("Kampala Legal Aid", InstitutionStatus.APPROVED))
        self.assertEqual((institution.billing_details.billing_email, institution.billing_details.tin),
                         ("ruth@legalaid.test", "1012345678"))
        self.assertEqual(services.current_subscription(institution).plan.name, "Starter")
        session = booking.sessions.get()
        self.assertEqual((session.status, session.deaf_user, session.institution),
                         (ScheduledSession.Status.PENDING, institution.user, institution))
        invoice = booking.invoice
        self.assertEqual((invoice.kind, invoice.total, invoice.status), (Invoice.Kind.ONE_OFF, 24_000, "issued"))
        self.assertLessEqual(invoice.due_date, self.day)
        line = invoice.lines.get()
        self.assertEqual((line.quantity, line.unit_price), (60, 400))
        sent = to_them()
        self.assertEqual([m.subject for m in sent], ["Your interpreter session is booked"])  # one email only
        email = sent[0]
        self.assertIn(invoice.number, email.body)
        self.assertIn(f"{invoice.due_date:%d %b %Y}", email.body)
        self.assertNotIn("password", email.body)
        self.assertIn(f"/booking/{booking.access_code}", email.alternatives[0][0])
        (name, content, mimetype), = email.attachments
        self.assertEqual((name, mimetype), (f"{invoice.number}.pdf", "application/pdf"))
        self.assertTrue(content.startswith(b"%PDF"))
        self.assertTrue(AuditLog.objects.filter(event=AuditLog.Event.ONE_OFF_ACCEPTED).exists())
        self.assertEqual(self.accept(booking).status_code, status.HTTP_400_BAD_REQUEST)  # once

    def test_the_organisation_gets_no_sign_in(self):
        booking = self.booking()
        self.accept(booking)
        booking.refresh_from_db()
        user = booking.institution.user
        self.assertFalse(user.has_usable_password())
        self.assertIsNone(user.email)
        self.assertFalse(User.objects.filter(email="ruth@legalaid.test").exists())
        self.assertNotEqual(str(user.phone_number), "+256772555111")  # a made-up number, never a real one
        self.assertFalse(user.phone_number.is_valid())
        self.client.force_authenticate(None)
        for login in ("ruth@legalaid.test", "+256772555111", str(user.phone_number)):
            response = self.client.post(reverse("auth-login"), {"identifier": login, "password": "anything"},
                                        format="json")
            self.assertNotEqual(response.status_code, status.HTTP_200_OK)

    def test_its_record_is_kept_out_of_the_admin_users_and_institutions_lists(self):
        booking = self.booking()
        self.accept(booking)
        booking.refresh_from_db()
        self.client.force_authenticate(self.ops)

        def ids(name):
            data = self.client.get(reverse(name)).data
            rows = data.get("results", data) if isinstance(data, dict) else data
            return {row["id"] for row in rows}

        self.assertNotIn(booking.institution.user_id, ids("administration:admin-users"))
        self.assertIn(self.admin.pk, ids("administration:admin-users"))
        self.assertNotIn(booking.institution.pk, ids("administration:admin-institutions"))
        self.assertIn(self.institution.pk, ids("administration:admin-institutions"))

    def test_the_same_organisation_booking_again_keeps_one_record(self):
        first = self.booking()
        self.accept(first)
        second = self.booking(organisation_name="Kampala Legal Aid Ltd", tin="")
        self.assertEqual(self.accept(second).status_code, status.HTTP_200_OK)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.institution, second.institution)
        self.assertEqual(second.institution.organisation_name, "Kampala Legal Aid Ltd")
        self.assertEqual(second.institution.billing_details.tin, "1012345678")  # kept when not given again
        self.assertNotEqual(first.invoice, second.invoice)
        self.assertNotEqual(first.access_code, second.access_code)

    def test_an_email_another_account_uses_is_no_problem(self):
        booking = self.booking(email=self.admin.email)
        self.assertEqual(self.accept(booking).status_code, status.HTTP_200_OK)
        booking.refresh_from_db()
        self.assertNotEqual(booking.institution, self.institution)
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.has_usable_password())

    def test_declining_needs_a_reason_and_tells_them(self):
        booking = self.booking()
        self.client.force_authenticate(self.ops)
        url = reverse("billing-admin-one-off-decline", args=[booking.pk])
        self.assertEqual(self.client.post(url, {"reason": ""}, format="json").status_code, 400)
        self.assertEqual(self.client.post(url, {"reason": "No interpreter free that day"}, format="json").status_code,
                         200)
        booking.refresh_from_db()
        self.assertEqual(booking.status, OneOffBooking.Status.DECLINED)
        self.assertIn("No interpreter free that day", mail.outbox[-1].body)

    def test_only_signconnect_administrators_review(self):
        booking = self.booking()
        self.client.force_authenticate(self.admin)  # an institution administrator
        self.assertEqual(self.client.get(reverse("billing-admin-one-off")).status_code, 403)
        self.assertEqual(self.client.post(reverse("billing-admin-one-off-accept", args=[booking.pk])).status_code,
                         403)
        self.client.force_authenticate(self.ops)
        listing = self.client.get(reverse("billing-admin-one-off"), {"status": "requested"}).data
        self.assertEqual([row["id"] for row in listing], [booking.pk])
        self.assertIn("Legal / Court", listing[0]["description"])
        self.assertEqual(listing[0]["link"], "")  # no link until it is accepted


class AcceptedBase(OneOffBase):
    def accepted(self, **over):
        booking = self.booking(**over)
        with self.captureOnCommitCallbacks(execute=True):
            self.accept(booking)
        booking.refresh_from_db()
        return booking

    def pay(self, booking):
        with self.captureOnCommitCallbacks(execute=True):
            services.mark_paid(booking.invoice, "AM-7", self.ops, paid_to="airtel_merchant")
        booking.refresh_from_db()

    def give_interpreter(self, session):
        with self.captureOnCommitCallbacks(execute=True):
            scheduling.assign_session(session.pk, self.interpreter)
        session.refresh_from_db()


class PaymentTests(AcceptedBase):
    def test_a_long_booking_is_booked_in_blocks_when_accepted(self):
        booking = self.accepted(duration=180)
        sessions = list(booking.sessions.order_by("time"))
        self.assertEqual([s.duration for s in sessions], [120, 60])  # 2-hour blocks
        self.assertTrue(all(s.institution_id == booking.institution_id for s in sessions))

    def test_the_payment_sends_one_receipt_with_the_link(self):
        booking = self.accepted()
        mail.outbox.clear()
        self.pay(booking)
        self.assertEqual(booking.status, OneOffBooking.Status.CONFIRMED)
        sent = to_them()
        self.assertEqual([m.subject for m in sent], [f"Payment received for {booking.invoice.number}"])
        self.assertIn("receipt", sent[0].body)
        self.assertIn(f"/booking/{booking.access_code}", sent[0].alternatives[0][0])
        self.assertNotIn("/dashboard/institution/billing", sent[0].alternatives[0][0])  # no sign-in to go to

    def test_a_booking_accepted_before_the_change_is_booked_when_paid(self):
        booking = self.accepted()
        booking.sessions.all().delete()  # accepted the old way: no session until paid
        self.pay(booking)
        self.assertEqual(booking.sessions.count(), 1)


class InterpreterEmailTests(AcceptedBase):
    def test_the_organisation_is_emailed_its_interpreters_name(self):
        booking = self.accepted(duration=180)
        mail.outbox.clear()
        first = booking.sessions.order_by("time").first()
        self.give_interpreter(first)
        sent = to_them()
        self.assertEqual([m.subject for m in sent], ["Your interpreter is confirmed"])
        self.assertIn(self.interpreter.user.full_name, sent[0].body)
        self.assertIn("part 1 of 2", sent[0].body)

    def test_other_bookings_send_no_such_email(self):
        session = ScheduledSession.objects.create(
            deaf_user=make_user(User.Role.DEAF_HOH), date=self.day, time="09:00", duration=60, session_type="general"
        )
        mail.outbox.clear()
        self.give_interpreter(session)
        self.assertEqual([m.subject for m in mail.outbox if m.subject == "Your interpreter is confirmed"], [])


class ReminderTests(AcceptedBase):
    def remind(self, booking):
        session = booking.sessions.order_by("time").first()
        self.give_interpreter(session)
        ScheduledSession.objects.filter(pk=session.pk).update(confirmed_at=session.starts_at - timedelta(days=3))
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            scheduling.send_due_reminders(now=session.starts_at - timedelta(hours=20))
        return to_them()

    def test_the_day_before_they_get_a_reminder_that_mentions_an_unpaid_invoice(self):
        booking = self.accepted()
        sent = self.remind(booking)
        self.assertEqual([m.subject for m in sent], ["Reminder: your interpreter session is tomorrow"])
        self.assertIn(self.interpreter.user.full_name, sent[0].body)
        self.assertIn(f"Invoice {booking.invoice.number}", sent[0].body)
        self.assertIn("not paid yet", sent[0].body)

    def test_a_paid_booking_reminder_says_nothing_about_paying(self):
        booking = self.accepted()
        self.pay(booking)
        sent = self.remind(booking)
        self.assertEqual(len(sent), 1)
        self.assertNotIn("not paid yet", sent[0].body)


@override_settings(LIVEKIT_URL="ws://livekit.test:7880", LIVEKIT_API_KEY="testkey", LIVEKIT_API_SECRET="s" * 40)
class LinkTests(AcceptedBase):
    def status_of(self, booking):
        self.client.force_authenticate(None)
        return self.client.get(reverse("billing-one-off-link", args=[booking.access_code]))

    def join(self, booking):
        self.client.force_authenticate(None)
        return self.client.post(reverse("billing-one-off-join", args=[booking.access_code]))

    def starting_soon(self, booking):
        """Move the booking's session to start in 5 minutes, so its call can open."""
        starts = timezone.localtime(timezone.now() + timedelta(minutes=5))
        session = booking.sessions.get()
        ScheduledSession.objects.filter(pk=session.pk).update(date=starts.date(), time=starts.time())
        session.refresh_from_db()
        return session

    def test_the_link_shows_the_booking_without_signing_in(self):
        booking = self.accepted()
        data = self.status_of(booking).data
        self.assertEqual(
            (data["organisation_name"], data["paid"], data["can_join"]), ("Kampala Legal Aid", False, False)
        )
        self.assertEqual(data["invoice"]["number"], booking.invoice.number)
        self.assertEqual([(b["state"], b["interpreter"]) for b in data["blocks"]], [("finding", "")])
        self.give_interpreter(booking.sessions.get())
        data = self.status_of(booking).data
        self.assertEqual([(b["state"], b["interpreter"]) for b in data["blocks"]],
                         [("confirmed", self.interpreter.user.full_name)])

    def test_a_wrong_or_declined_link_is_not_found(self):
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(reverse("billing-one-off-link", args=["nope"])).status_code, 404)
        booking = self.accepted()
        OneOffBooking.objects.filter(pk=booking.pk).update(status=OneOffBooking.Status.DECLINED)
        self.assertEqual(self.status_of(booking).status_code, 404)

    def test_the_call_stays_closed_until_the_invoice_is_paid_for_both_sides(self):
        booking = self.accepted()
        session = self.starting_soon(booking)
        self.give_interpreter(session)
        response = self.join(booking)
        self.assertEqual((response.status_code, response.data["code"]), (402, "unpaid"))
        with self.assertRaisesMessage(scheduling.BookingNotAvailable, "invoice is paid"):
            scheduling.start_call(session.pk, self.interpreter.user)
        self.assertFalse(ServiceRequest.objects.filter(requester=booking.institution.user).exists())

    def test_once_paid_the_link_opens_the_call_as_the_organisation(self):
        booking = self.accepted()
        session = self.starting_soon(booking)
        self.give_interpreter(session)
        self.pay(booking)
        self.assertTrue(self.status_of(booking).data["can_join"])
        response = self.join(booking)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["token"])
        self.assertEqual(response.data["name"], "Kampala Legal Aid")
        call = ServiceRequest.objects.get(requester=booking.institution.user)
        self.assertEqual((call.institution, call.interpreter), (booking.institution, self.interpreter))
        self.assertEqual(self.join(booking).status_code, 200)  # again: the same call
        self.assertEqual(ServiceRequest.objects.filter(requester=booking.institution.user).count(), 1)

    def test_too_early_or_still_without_an_interpreter(self):
        booking = self.accepted()
        self.pay(booking)
        response = self.join(booking)  # five days away
        self.assertEqual((response.status_code, response.data["code"]), (409, "not_open"))
        self.assertIn("The call opens at", response.data["detail"])
        self.starting_soon(booking)
        response = self.join(booking)
        self.assertEqual((response.status_code, response.data["code"]), (409, "no_interpreter"))


class PrepaidChargeTests(OneOffBase):
    def call(self, booking, minutes):
        """The booked session's call, ended after `minutes`."""
        session = booking.sessions.get()
        now = timezone.now()
        request = ServiceRequest.objects.create(
            requester=booking.institution.user,
            institution=booking.institution,
            interpreter=self.interpreter,
            status=ServiceRequest.Status.COMPLETED,
            assigned_at=now - timedelta(minutes=minutes),
            ended_at=now,
            description="Booked session",
        )
        session.service_request = request
        session.save(update_fields=["service_request"])
        return charging.charge_session(request)

    def paid_booking(self):
        booking = self.booking()
        self.accept(booking)
        booking.refresh_from_db()
        services.mark_paid(booking.invoice, "FT1", self.ops)
        booking.refresh_from_db()
        return booking

    def test_the_booked_minutes_are_never_charged_again_only_the_minutes_over(self):
        booking = self.paid_booking()
        charge = self.call(booking, 70)  # 10 minutes past the hour booked
        self.assertEqual((charge.trial, charge.free_minutes, charge.units), (False, 60, 10))
        self.assertEqual(charging.usage(booking.institution)["used"], 10)
        prepaid, rest = charge.free_earning_entry, charge.earning_entry
        self.assertEqual((prepaid.amount, prepaid.status), (60 * 300, WalletEntry.Status.COMPLETED))
        self.assertIsNone(prepaid.available_at)  # paid as soon as the session ends
        self.assertIn("paid in advance", prepaid.description)
        self.assertEqual((rest.amount, rest.status), (10 * 300, WalletEntry.Status.COMPLETED))

    def test_a_one_off_account_gets_no_free_trial_calls(self):
        booking = self.paid_booking()
        request = ServiceRequest.objects.create(
            requester=booking.institution.user,
            institution=booking.institution,
            interpreter=self.interpreter,
            status=ServiceRequest.Status.COMPLETED,
            assigned_at=timezone.now() - timedelta(minutes=20),
            ended_at=timezone.now(),
            description="Another call",
        )
        charge = charging.charge_session(request)
        self.assertEqual((charge.trial, charge.free_minutes, charge.units), (False, 0, 20))

    def test_a_one_off_institution_is_still_a_normal_institution_elsewhere(self):
        booking = self.paid_booking()
        self.assertTrue(one_off.is_one_off_institution(booking.institution))
        self.assertFalse(one_off.is_one_off_institution(self.institution))
