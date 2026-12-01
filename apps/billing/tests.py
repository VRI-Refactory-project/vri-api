"""Institution billing, batch 1: plans, subscriptions with a free trial, invoices and the sweep."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.audit.models import AuditLog
from apps.institutions.models import InstitutionStatus
from apps.institutions.test_sessions import make_staff
from apps.institutions.test_staff import make_institution
from apps.service_requests.test_offers import make_user

from . import company, pdf, services
from .models import BillingDetails, BillingPeriod, Invoice, Plan, Subscription

User = get_user_model()
Status = Subscription.Status
MONTHLY, ANNUAL = BillingPeriod.MONTHLY, BillingPeriod.ANNUAL
REAL_COMPANY = dict(
    SIGNCONNECT_TIN="1012345678",
    SIGNCONNECT_BANK_NAME="Demo Bank",
    SIGNCONNECT_BANK_ACCOUNT_NAME="SignConnect Ltd",
    SIGNCONNECT_BANK_ACCOUNT_NUMBER="0123456789",
    SIGNCONNECT_BANK_BRANCH="Kampala Road",
    SIGNCONNECT_BANK_SWIFT="DEMOUGKA",
    SIGNCONNECT_BILLING_EMAIL="accounts@signconnect.test",
    SIGNCONNECT_PHONE="+256 700 123456",
)


@override_settings(
    BILLING_TRIAL_DAYS=7,
    BILLING_PAYMENT_TERMS_DAYS=14,
    BILLING_RENEWAL_NOTICE_DAYS=5,
    BILLING_VAT_PERCENT=18,
    FRONTEND_URL="https://web.test",
)
class BillingBase(APITestCase):
    def setUp(self):
        self.admin = make_institution("0700001000", "Mulago Hospital")
        self.institution = self.admin.institution_staff.institution
        self.staff = make_staff(self.admin)
        self.plan = Plan.objects.get(name="Standard")  # one of the placeholder plans
        self.client.force_authenticate(self.admin)

    def subscribe(self, plan=None, period=MONTHLY):
        return self.client.post(
            reverse("billing-subscription"), {"plan": (plan or self.plan).pk, "billing_period": period}, format="json"
        )

    def sub(self):
        return Subscription.objects.get(institution=self.institution, status__in=services.OPEN)


class PlanTests(BillingBase):
    def test_the_placeholder_plans_are_there(self):
        names = [p["name"] for p in self.client.get(reverse("billing-plans")).data]
        self.assertEqual(names, ["Starter", "Standard", "Premium"])

    def test_retired_plans_are_not_offered(self):
        Plan.objects.filter(name="Premium").update(is_active=False)
        names = [p["name"] for p in self.client.get(reverse("billing-plans")).data]
        self.assertNotIn("Premium", names)

    def test_a_signconnect_admin_creates_and_changes_plans(self):
        self.client.force_authenticate(make_user(User.Role.ADMIN))
        created = self.client.post(
            reverse("billing-admin-plans"),
            {"name": "Clinic", "minutes_per_month": 500, "monthly_price": 200000, "annual_price": 2000000},
            format="json",
        )
        self.assertEqual(created.status_code, status.HTTP_201_CREATED, created.data)
        changed = self.client.patch(
            reverse("billing-admin-plan", args=[created.data["id"]]), {"monthly_price": 180000}, format="json"
        )
        self.assertEqual(changed.data["monthly_price"], 180000)
        self.assertEqual(AuditLog.objects.filter(event=AuditLog.Event.PLAN_SAVED).count(), 2)

    def test_institutions_cannot_edit_plans(self):
        response = self.client.post(reverse("billing-admin-plans"), {"name": "Free"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class AccessTests(BillingBase):
    def test_staff_never_see_billing(self):
        self.client.force_authenticate(self.staff)
        for name in ("billing-plans", "billing-subscription", "billing-invoices", "billing-details"):
            response = self.client.get(reverse(name))
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, name)
        self.assertEqual(response.data["code"], "billing_admin_required")

    def test_deaf_users_and_interpreters_are_refused(self):
        for role in (User.Role.DEAF_HOH, User.Role.INTERPRETER):
            self.client.force_authenticate(make_user(role))
            self.assertEqual(self.client.get(reverse("billing-subscription")).status_code, 403)

    def test_a_pending_institution_cannot_subscribe(self):
        pending = make_institution("0700001001", "New Clinic", status=InstitutionStatus.PENDING)
        self.client.force_authenticate(pending)
        self.assertEqual(self.subscribe().status_code, status.HTTP_403_FORBIDDEN)

    def test_one_institution_cannot_see_anothers_invoices(self):
        self.subscribe(period=MONTHLY)
        services.sweep(now=timezone.now() + timedelta(days=8))
        invoice = Invoice.objects.get()
        other = make_institution("0700001002", "Nsambya Hospital")
        self.client.force_authenticate(other)
        self.assertEqual(self.client.get(reverse("billing-invoices")).data, [])
        pdf_url = reverse("billing-invoice-pdf", args=[invoice.pk])
        self.assertEqual(self.client.get(pdf_url).status_code, status.HTTP_404_NOT_FOUND)


class TrialTests(BillingBase):
    def test_the_first_subscription_starts_a_free_trial_with_no_invoice(self):
        response = self.subscribe()

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        sub = self.sub()
        self.assertEqual(sub.status, Status.TRIAL)
        self.assertAlmostEqual(sub.trial_ends_at, timezone.now() + timedelta(days=7), delta=timedelta(minutes=1))
        self.assertEqual(sub.price, self.plan.monthly_price)
        self.assertFalse(Invoice.objects.exists())
        self.assertTrue(AuditLog.objects.filter(event=AuditLog.Event.SUBSCRIPTION_STARTED).exists())

    def test_only_one_open_subscription(self):
        self.subscribe()
        self.assertEqual(self.subscribe().status_code, status.HTTP_400_BAD_REQUEST)

    def test_cancelling_during_the_trial_ends_it_and_nothing_is_owed(self):
        self.subscribe()
        response = self.client.post(reverse("billing-subscription-cancel"))

        self.assertEqual(response.data["status"], Status.CANCELLED)
        services.sweep(now=timezone.now() + timedelta(days=30))
        self.assertFalse(Invoice.objects.exists())

    def test_the_trial_is_only_once(self):
        self.subscribe()
        self.client.post(reverse("billing-subscription-cancel"))

        self.subscribe()

        sub = self.sub()
        self.assertEqual(sub.status, Status.ACTIVE)  # no second trial
        self.assertEqual(Invoice.objects.count(), 1)  # invoiced straight away
        self.assertFalse(self.client.get(reverse("billing-subscription")).data["trial_available"])

    def test_the_trial_ending_starts_the_plan_and_issues_the_first_invoice(self):
        self.subscribe(period=ANNUAL)
        trial_end = self.sub().trial_ends_at

        counts = services.sweep(now=trial_end + timedelta(minutes=1))

        self.assertEqual(counts["trials_ended"], 1)
        sub = self.sub()
        self.assertEqual(sub.status, Status.ACTIVE)
        self.assertEqual(sub.current_period_start, trial_end)
        self.assertEqual(timezone.localtime(sub.current_period_end).year, timezone.localtime(trial_end).year + 1)
        invoice = Invoice.objects.get()
        self.assertEqual(invoice.subtotal, self.plan.annual_price)
        self.assertEqual(invoice.vat_amount, services.vat_for(self.plan.annual_price, 18))
        self.assertEqual(invoice.total, invoice.subtotal + invoice.vat_amount)
        self.assertRegex(invoice.number, r"^SC-INV-\d{4}-0001$")

    def test_a_plan_change_during_the_trial_applies_at_once(self):
        self.subscribe()
        premium = Plan.objects.get(name="Premium")

        self.client.post(
            reverse("billing-subscription-change"), {"plan": premium.pk, "billing_period": ANNUAL}, format="json"
        )

        sub = self.sub()
        self.assertEqual((sub.plan, sub.billing_period, sub.price), (premium, ANNUAL, premium.annual_price))


class ActiveSubscriptionTests(BillingBase):
    def setUp(self):
        super().setUp()
        self.subscribe()
        self.trial_end = self.sub().trial_ends_at
        services.sweep(now=self.trial_end + timedelta(minutes=1))  # active, first invoice issued

    def test_a_plan_change_after_the_trial_applies_from_the_next_period(self):
        starter = Plan.objects.get(name="Starter")
        self.client.post(
            reverse("billing-subscription-change"), {"plan": starter.pk, "billing_period": MONTHLY}, format="json"
        )
        sub = self.sub()
        self.assertEqual(sub.plan, self.plan)
        self.assertEqual(sub.next_plan, starter)

        services.sweep(now=sub.current_period_end + timedelta(minutes=1))

        self.assertEqual(self.sub().plan, starter)

    def test_the_renewal_invoice_goes_out_five_days_before_the_period_ends(self):
        end = self.sub().current_period_end
        services.sweep(now=end - timedelta(days=6))
        self.assertEqual(Invoice.objects.count(), 1)

        services.sweep(now=end - timedelta(days=5))
        services.sweep(now=end - timedelta(days=4))  # repeated sweeps issue it once

        renewal = Invoice.objects.order_by("issued_at").last()
        self.assertEqual(Invoice.objects.count(), 2)
        self.assertEqual(renewal.period_start, end)

    def test_cancelling_after_the_trial_keeps_service_to_the_period_end(self):
        end = self.sub().current_period_end
        self.client.post(reverse("billing-subscription-cancel"))

        sub = self.sub()
        self.assertEqual(sub.status, Status.ACTIVE)
        self.assertTrue(sub.cancel_at_period_end)
        services.sweep(now=end - timedelta(days=5))
        self.assertEqual(Invoice.objects.count(), 1)  # no renewal invoice

        services.sweep(now=end + timedelta(minutes=1))
        self.assertEqual(Subscription.objects.get(institution=self.institution).status, Status.CANCELLED)

    def test_a_cancellation_can_be_undone_before_the_period_ends(self):
        end = self.sub().current_period_end
        self.client.post(reverse("billing-subscription-cancel"))
        services.sweep(now=end - timedelta(days=5))  # no renewal while cancelled

        response = self.client.post(reverse("billing-subscription-resume"))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.data["cancel_at_period_end"])
        services.sweep(now=end - timedelta(days=4))
        self.assertEqual(Invoice.objects.exclude(status=Invoice.Status.CANCELLED).count(), 2)  # renewal issued
        services.sweep(now=end + timedelta(minutes=1))
        self.assertGreater(self.sub().current_period_start, self.trial_end)  # renewed, not ended

    def test_only_a_cancelled_subscription_can_be_resumed(self):
        response = self.client.post(reverse("billing-subscription-resume"))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def past_due_date(self, invoice):
        """A moment the day after the invoice was due."""
        return timezone.make_aware(
            timezone.datetime.combine(invoice.due_date + timedelta(days=1), timezone.datetime.min.time())
        ) + timedelta(hours=12)

    def test_unpaid_invoices_become_overdue_and_paying_clears_it(self):
        invoice = Invoice.objects.get()
        services.sweep(now=self.past_due_date(invoice))

        invoice.refresh_from_db()
        self.assertEqual(invoice.status, Invoice.Status.OVERDUE)
        self.assertEqual(self.sub().status, Status.PAST_DUE)

        self.client.force_authenticate(make_user(User.Role.ADMIN))
        response = self.client.post(
            reverse("billing-admin-mark-paid", args=[invoice.pk]), {"reference": "FT26335XYZ"}, format="json"
        )

        self.assertEqual(response.data["status"], Invoice.Status.PAID)
        self.assertEqual(response.data["paid_reference"], "FT26335XYZ")
        self.assertEqual(self.sub().status, Status.ACTIVE)
        self.assertTrue(AuditLog.objects.filter(event=AuditLog.Event.INVOICE_PAID).exists())

    def test_emergencies_are_never_refused_because_of_billing(self):
        services.sweep(now=self.past_due_date(Invoice.objects.get()))  # overdue
        self.assertTrue(services.may_start_session(self.institution, emergency=True))


class InvoiceAdminTests(BillingBase):
    def setUp(self):
        super().setUp()
        self.subscribe()
        # Invoice emails go out once the transaction commits.
        with self.captureOnCommitCallbacks(execute=True):
            services.sweep(now=self.sub().trial_ends_at + timedelta(minutes=1))
        self.invoice = Invoice.objects.get()
        self.client.force_authenticate(make_user(User.Role.ADMIN))

    def test_numbers_run_in_order(self):
        second = services.issue_invoice(self.institution, [("Top-up", 1, 1000)])
        self.assertEqual(int(second.number[-4:]), int(self.invoice.number[-4:]) + 1)

    def test_vat_is_18_percent_rounded(self):
        self.assertEqual(services.vat_for(400_000, 18), 72_000)
        self.assertEqual(services.vat_for(5, 18), 1)  # 0.9 rounds up

    def test_mark_paid_needs_a_reference_and_happens_once(self):
        url = reverse("billing-admin-mark-paid", args=[self.invoice.pk])
        self.assertEqual(self.client.post(url, {"reference": "  "}, format="json").status_code, 400)
        self.client.post(url, {"reference": "FT1"}, format="json")
        self.assertEqual(self.client.post(url, {"reference": "FT2"}, format="json").status_code, 400)

    def test_recording_the_efris_number(self):
        response = self.client.post(
            reverse("billing-admin-fdn", args=[self.invoice.pk]), {"fdn": "324019876543"}, format="json"
        )
        self.assertEqual(response.data["efris_fdn"], "324019876543")
        self.assertTrue(AuditLog.objects.filter(event=AuditLog.Event.INVOICE_FDN_RECORDED).exists())

    def test_cancelling_an_invoice_needs_a_reason(self):
        url = reverse("billing-admin-cancel", args=[self.invoice.pk])
        response = self.client.post(url, {"reason": "Issued in error"}, format="json")
        self.assertEqual(response.data["status"], Invoice.Status.CANCELLED)
        self.assertEqual(response.data["cancel_reason"], "Issued in error")

    def test_filter_and_search(self):
        url = reverse("billing-admin-invoices")
        self.assertEqual(len(self.client.get(url, {"status": "issued"}).data), 1)
        self.assertEqual(self.client.get(url, {"status": "paid"}).data, [])
        self.assertEqual(len(self.client.get(url, {"search": "Mulago"}).data), 1)
        self.assertEqual(self.client.get(url, {"status": "nope"}).status_code, 400)

    def test_the_institution_gets_an_email_with_the_invoice(self):
        self.assertTrue(any(self.invoice.number in m.subject for m in mail.outbox))


class DetailsAndPdfTests(BillingBase):
    def test_billing_details_default_to_the_admin_email(self):
        data = self.client.get(reverse("billing-details")).data
        self.assertEqual(data["billing_email"], "")
        self.assertEqual(data["default_email"], self.admin.email)
        self.assertEqual(data["institution_name"], "Mulago Hospital")

        self.client.patch(
            reverse("billing-details"), {"billing_email": "accounts@mulago.example", "tin": "1001234567"}, format="json"
        )
        self.assertEqual(services.billing_email(self.institution), "accounts@mulago.example")
        self.assertEqual(BillingDetails.objects.get().tin, "1001234567")

    def test_invoices_copy_who_they_are_billed_to(self):
        BillingDetails.objects.create(institution=self.institution, address="Mulago Hill", tin="1001234567")
        invoice = services.issue_invoice(self.institution, [("Starter plan", 1, 150_000)])
        self.assertEqual((invoice.bill_to_name, invoice.bill_to_tin), ("Mulago Hospital", "1001234567"))

    def test_placeholder_company_details_are_reported(self):
        self.assertTrue(company.is_placeholder())
        self.assertIn("TIN", company.missing_details())
        with override_settings(**REAL_COMPANY):
            self.assertFalse(company.is_placeholder())

    def test_the_invoice_pdf_downloads(self):
        invoice = services.issue_invoice(self.institution, [("Standard plan", 1, 400_000)])
        response = self.client.get(reverse("billing-invoice-pdf", args=[invoice.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertTrue(response.content.startswith(b"%PDF-"))

    def test_placeholder_bank_details_are_printed_until_the_real_ones_are_set(self):
        bank = dict(company.company_details()["bank"])
        self.assertEqual(bank["Account number"], "0000000000")
        with override_settings(**REAL_COMPANY):
            bank = dict(company.company_details()["bank"])
            self.assertEqual(bank["Account number"], "0123456789")

    def test_paid_and_cancelled_invoices_render(self):
        invoice = services.issue_invoice(self.institution, [("Standard plan", 1, 400_000)])
        cases = (
            ("paid", {"paid_at": timezone.now(), "paid_reference": "FT1"}),
            ("cancelled", {"cancel_reason": "Issued in error"}),
        )
        for new_status, extra in cases:
            Invoice.objects.filter(pk=invoice.pk).update(status=new_status, **extra)
            invoice.refresh_from_db()
            self.assertTrue(pdf.invoice_pdf(invoice).startswith(b"%PDF-"))

    def test_the_proforma_downloads_for_a_plan(self):
        url = reverse("billing-proforma")
        response = self.client.get(url, {"plan": self.plan.pk, "period": ANNUAL})
        self.assertTrue(response.content.startswith(b"%PDF-"))
        self.assertEqual(self.client.get(url, {"plan": self.plan.pk, "period": "weekly"}).status_code, 400)

    def test_the_admin_sees_which_company_details_are_missing(self):
        self.client.force_authenticate(make_user(User.Role.ADMIN))
        data = self.client.get(reverse("billing-admin-company")).data
        self.assertTrue(data["placeholder"])
        self.assertEqual(data["tin"], "1000000000")
