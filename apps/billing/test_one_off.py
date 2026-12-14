"""Card G: one-off bookings from the landing page. Paid first: request, admin accepts (account + invoice) or
declines, the payment books the session, and its minutes are never charged again."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status

from apps.audit.models import AuditLog
from apps.institutions.models import InstitutionStaff, InstitutionStatus, StaffRole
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


class ReviewTests(OneOffBase):
    def test_accepting_makes_a_simple_account_and_sends_the_invoice(self):
        booking = self.booking()
        response = self.accept(booking)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        booking.refresh_from_db()
        self.assertEqual(booking.status, OneOffBooking.Status.ACCEPTED)
        user = User.objects.get(email="ruth@legalaid.test")
        self.assertEqual((user.role, user.must_change_password), (User.Role.INSTITUTION, True))
        self.assertTrue(user.email_verified)
        institution = booking.institution
        self.assertEqual((institution.organisation_name, institution.status),
                         ("Kampala Legal Aid", InstitutionStatus.APPROVED))
        self.assertEqual(InstitutionStaff.objects.get(user=user).role, StaffRole.ADMIN)
        self.assertEqual(institution.billing_details.tin, "1012345678")
        self.assertEqual(services.current_subscription(institution).plan.name, "Starter")
        invoice = booking.invoice
        self.assertEqual((invoice.kind, invoice.total, invoice.status), (Invoice.Kind.ONE_OFF, 24_000, "issued"))
        self.assertLessEqual(invoice.due_date, self.day)
        line = invoice.lines.get()
        self.assertEqual((line.quantity, line.unit_price), (60, 400))
        sent = next(m for m in mail.outbox if m.subject == "Your SignConnect booking: account and invoice")
        self.assertIn("temporary password", sent.body)
        self.assertIn(invoice.number, sent.body)
        self.assertTrue(AuditLog.objects.filter(event=AuditLog.Event.ONE_OFF_ACCEPTED).exists())
        self.assertEqual(self.accept(booking).status_code, status.HTTP_400_BAD_REQUEST)  # once

    def test_accepting_sends_one_email_with_the_invoice_and_the_password(self):
        booking = self.booking()
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            self.accept(booking)
        to_them = [m for m in mail.outbox if "ruth@legalaid.test" in m.to]
        self.assertEqual([m.subject for m in to_them], ["Your SignConnect booking: account and invoice"])
        booking.refresh_from_db()
        body = to_them[0].body
        self.assertIn(booking.invoice.number, body)
        self.assertIn("temporary password", body)
        self.assertIn(f"{booking.invoice.due_date:%d %b %Y}", body)

    def test_an_email_already_in_use_is_refused_and_nothing_is_made(self):
        booking = self.booking(email=self.admin.email)
        response = self.accept(booking)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("already uses", response.data["detail"])
        booking.refresh_from_db()
        self.assertEqual(booking.status, OneOffBooking.Status.REQUESTED)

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


class PaymentTests(OneOffBase):
    def test_the_payment_books_the_session_in_blocks_and_offers_it(self):
        booking = self.booking(duration=180)
        self.accept(booking)
        booking.refresh_from_db()
        services.mark_paid(booking.invoice, "AM-7", self.ops, paid_to="airtel_merchant")
        booking.refresh_from_db()
        self.assertEqual(booking.status, OneOffBooking.Status.CONFIRMED)
        sessions = list(booking.sessions.order_by("time"))
        self.assertEqual([s.duration for s in sessions], [120, 60])  # 2-hour blocks
        self.assertTrue(all(s.institution_id == booking.institution_id for s in sessions))
        self.assertEqual(sessions[0].deaf_user, booking.institution.user)
        self.assertEqual(sessions[0].status, ScheduledSession.Status.PENDING)
        self.assertTrue(booking.institution.user.notifications.filter(title="Your session is booked").exists())
        self.assertIn("Your session is booked", mail.outbox[-1].body)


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
        self.assertEqual(prepaid.available_at, charge.ended_at + timedelta(days=14))  # the money is in: 14 days
        self.assertIn("paid in advance", prepaid.description)
        self.assertEqual((rest.amount, rest.status), (10 * 300, WalletEntry.Status.PENDING))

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
