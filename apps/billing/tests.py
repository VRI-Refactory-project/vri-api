"""Institution billing: plans, plan changes, the monthly invoice, invoice administration and PDFs (pricing v2)."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status

from apps.audit.models import AuditLog
from apps.institutions.models import InstitutionStatus
from apps.institutions.test_staff import make_institution
from apps.service_requests.test_offers import make_user

from . import company, pdf, services
from .models import BillingDetails, Invoice, Plan, SessionCharge, Subscription
from .test_charging import ChargingBase

User = get_user_model()
Status = Subscription.Status
REAL_COMPANY = dict(
    SIGNCONNECT_TIN="1012345678",
    SIGNCONNECT_BANK_NAME="Demo Bank",
    SIGNCONNECT_BANK_ACCOUNT_NAME="SignConnect Ltd",
    SIGNCONNECT_BANK_ACCOUNT_NUMBER="0123456789",
    SIGNCONNECT_BANK_BRANCH="Kampala Road",
    SIGNCONNECT_BANK_SWIFT="DEMOUGKA",
    SIGNCONNECT_BILLING_EMAIL="accounts@signconnect.test",
    SIGNCONNECT_PHONE="+256 700 123456",
    SIGNCONNECT_AIRTEL_MERCHANT_CODE="123456",
)


class BillingBase(ChargingBase):
    def setUp(self):
        super().setUp()
        self.client.force_authenticate(self.admin)

    def change(self, plan):
        return self.client.post(
            reverse("billing-subscription-change"), {"plan": plan.pk, "billing_period": "monthly"}, format="json"
        )

    def sub(self):
        return Subscription.objects.get(institution=self.institution, status__in=services.OPEN)

    def lines(self, invoice):
        return [(line.description, line.quantity, line.unit_price, line.amount) for line in invoice.lines.all()]


class PlanTests(BillingBase):
    def test_the_package_plans(self):
        plans = {p["name"]: p for p in self.client.get(reverse("billing-plans")).data}
        self.assertEqual(list(plans), ["Starter", "Standard", "Premium"])
        figures = {
            name: (p["monthly_price"], p["minutes_per_month"], p["rate_per_minute"]) for name, p in plans.items()
        }
        self.assertEqual(
            figures, {"Starter": (0, 0, 400), "Standard": (55_000, 150, 350), "Premium": (150_000, 500, 300)}
        )
        self.assertTrue(plans["Starter"]["is_default"])
        self.assertIn("Support 24/7", plans["Premium"]["features"])

    def test_retired_plans_are_not_offered(self):
        Plan.objects.filter(name="Premium").update(is_active=False)
        names = [p["name"] for p in self.client.get(reverse("billing-plans")).data]
        self.assertNotIn("Premium", names)

    def test_a_signconnect_admin_creates_and_changes_plans(self):
        self.client.force_authenticate(make_user(User.Role.ADMIN))
        created = self.client.post(
            reverse("billing-admin-plans"),
            {
                "name": "Clinic",
                "minutes_per_month": 300,
                "monthly_price": 100_000,
                "rate_per_minute": 320,
                "features": ["300 minutes included", "  "],
            },
            format="json",
        )
        self.assertEqual(created.status_code, status.HTTP_201_CREATED, created.data)
        self.assertEqual(created.data["features"], ["300 minutes included"])
        changed = self.client.patch(
            reverse("billing-admin-plan", args=[created.data["id"]]), {"rate_per_minute": 310}, format="json"
        )
        self.assertEqual(changed.data["rate_per_minute"], 310)
        self.assertEqual(AuditLog.objects.filter(event=AuditLog.Event.PLAN_SAVED).count(), 2)

    def test_a_plan_needs_a_price_per_minute(self):
        self.client.force_authenticate(make_user(User.Role.ADMIN))
        response = self.client.post(
            reverse("billing-admin-plans"), {"name": "Free", "minutes_per_month": 0, "monthly_price": 0}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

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

    def test_a_pending_institution_has_no_billing(self):
        pending = make_institution("0700001001", "New Clinic", status=InstitutionStatus.PENDING)
        self.client.force_authenticate(pending)
        self.assertEqual(self.client.get(reverse("billing-subscription")).status_code, status.HTTP_403_FORBIDDEN)
        self.assertIsNone(services.ensure_default_subscription(pending.institution_staff.institution))

    def test_one_institution_cannot_see_anothers_invoices(self):
        invoice = services.issue_invoice(self.institution, [("Standard plan", 1, 55_000)])
        other = make_institution("0700001002", "Nsambya Hospital")
        self.client.force_authenticate(other)
        self.assertEqual(self.client.get(reverse("billing-invoices")).data, [])
        pdf_url = reverse("billing-invoice-pdf", args=[invoice.pk])
        self.assertEqual(self.client.get(pdf_url).status_code, status.HTTP_404_NOT_FOUND)


class DefaultPlanApiTests(BillingBase):
    def test_the_admin_finds_the_institution_on_starter_with_five_trial_calls(self):
        data = self.client.get(reverse("billing-subscription")).data
        self.assertEqual(data["subscription"]["plan"]["name"], "Starter")
        self.assertEqual(data["trial"], {"calls_total": 5, "calls_used": 0, "calls_left": 5, "minutes_per_call": 10})
        self.assertFalse(Invoice.objects.exists())


class PlanChangeTests(BillingBase):
    def test_upgrading_starts_at_once_with_the_months_fee(self):
        self.on_plan()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.change(self.standard)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        sub = self.sub()
        terms = (sub.plan, sub.price, sub.minutes_per_month, sub.rate_per_minute)
        self.assertEqual(terms, (self.standard, 55_000, 150, 350))
        self.assertLess(timezone.now() - sub.current_period_start, timedelta(minutes=1))
        invoice = Invoice.objects.get()
        # No VAT: SignConnect is not VAT registered.
        figures = (invoice.kind, invoice.subtotal, invoice.vat_amount, invoice.total)
        self.assertEqual(figures, (Invoice.Kind.PLAN, 55_000, 0, 55_000))
        self.assertTrue(any(invoice.number in m.subject for m in mail.outbox))

    def test_upgrading_invoices_the_minutes_used_so_far_on_the_old_plan(self):
        self.on_plan()
        self.use_up_trial()
        self.session(self.staff, minutes=30)
        self.change(self.premium)
        lines = self.lines(Invoice.objects.get())
        self.assertIn(30 * 400, [amount for *_, amount in lines])
        self.assertIn(150_000, [amount for *_, amount in lines])

    def test_a_lower_plan_applies_from_the_next_month(self):
        sub = self.on_plan(self.premium)
        self.change(self.standard)
        sub.refresh_from_db()
        self.assertEqual((sub.plan, sub.next_plan), (self.premium, self.standard))

        services.sweep(now=sub.current_period_end + timedelta(minutes=1))
        sub.refresh_from_db()
        self.assertEqual((sub.plan, sub.price), (self.standard, 55_000))
        self.assertEqual(Invoice.objects.get().subtotal, 55_000)

    def test_cancelling_a_plan_moves_to_starter_at_the_months_end(self):
        sub = self.on_plan(self.standard)
        response = self.client.post(reverse("billing-subscription-cancel"))
        self.assertTrue(response.data["cancel_at_period_end"])
        services.sweep(now=sub.current_period_end + timedelta(minutes=1))
        sub.refresh_from_db()
        self.assertEqual((sub.plan, sub.status, sub.price), (self.starter, Status.ACTIVE, 0))
        self.assertFalse(Invoice.objects.exists())  # nothing used, no fee on Starter

    def test_a_cancellation_can_be_undone(self):
        sub = self.on_plan(self.standard)
        self.client.post(reverse("billing-subscription-cancel"))
        response = self.client.post(reverse("billing-subscription-resume"))
        self.assertFalse(response.data["cancel_at_period_end"])
        services.sweep(now=sub.current_period_end + timedelta(minutes=1))
        sub.refresh_from_db()
        self.assertEqual(sub.plan, self.standard)

    def test_starter_has_nothing_to_cancel(self):
        self.on_plan()
        response = self.client.post(reverse("billing-subscription-cancel"))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("no monthly fee", response.data["detail"])

    def test_choosing_the_current_plan_again(self):
        self.on_plan(self.standard)
        self.assertIn("already your plan", self.change(self.standard).data["detail"])


class MonthlyInvoiceTests(BillingBase):
    def close_month(self, sub):
        with self.captureOnCommitCallbacks(execute=True):
            return services.sweep(now=sub.current_period_end + timedelta(minutes=1))

    def test_standard_extra_minutes_and_the_next_months_fee(self):
        sub = self.on_plan(self.standard)
        self.use_up_trial()
        self.session(self.staff, minutes=100)
        self.session(self.staff, minutes=110)

        self.assertEqual(self.close_month(sub)["months_closed"], 1)

        invoice = Invoice.objects.get()
        lines = self.lines(invoice)
        self.assertIn(60 * 350, [amount for *_, amount in lines])
        self.assertTrue(any(d.startswith("Extra minutes") and "210 used of 150 included" in d for d, *_ in lines))
        self.assertTrue(any(d.startswith("Standard plan,") and amount == 55_000 for d, _, _, amount in lines))
        self.assertEqual(invoice.subtotal, 21_000 + 55_000)

    def test_starter_with_no_calls_gets_no_invoice(self):
        sub = self.on_plan()
        self.close_month(sub)
        self.assertFalse(Invoice.objects.exists())

    def test_starter_minutes_used(self):
        sub = self.on_plan()
        self.use_up_trial()
        self.session(self.staff, minutes=30)
        self.close_month(sub)
        invoice = Invoice.objects.get()
        self.assertEqual((invoice.kind, invoice.subtotal), (Invoice.Kind.OVERAGE, 12_000))
        self.assertTrue(self.lines(invoice)[0][0].startswith("Minutes used"))

    def test_free_trial_calls_are_listed_at_no_charge_and_long_calls_count_once(self):
        sub = self.on_plan()
        self.session(self.staff, minutes=8)  # a trial call, free
        for _ in range(4):
            self.session(self.staff, minutes=1)
        self.session(self.staff, minutes=130)  # long: still counts 130
        self.close_month(sub)
        lines = self.lines(Invoice.objects.get())
        self.assertFalse(any(d.startswith("Long call on") for d, *_ in lines))
        self.assertTrue(any(d.startswith("Free trial calls: 5 calls") and amount == 0 for d, _, _, amount in lines))
        self.assertEqual(Invoice.objects.get().subtotal, 130 * 400)

    def test_a_month_is_invoiced_once(self):
        sub = self.on_plan(self.standard)
        self.close_month(sub)
        self.close_month(sub)
        services.sweep(now=sub.current_period_end + timedelta(minutes=2))
        self.assertEqual(Invoice.objects.count(), 1)

    def test_unpaid_invoices_become_overdue_and_paying_clears_it(self):
        sub = self.on_plan(self.standard)
        self.close_month(sub)
        invoice = Invoice.objects.get()
        later = timezone.make_aware(
            timezone.datetime.combine(invoice.due_date + timedelta(days=1), timezone.datetime.min.time())
        ) + timedelta(hours=12)
        services.sweep(now=later)
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, Invoice.Status.OVERDUE)
        self.assertEqual(self.sub().status, Status.PAST_DUE)

        services.mark_paid(invoice, "FT26335XYZ", make_user(User.Role.ADMIN))
        self.assertEqual(self.sub().status, Status.ACTIVE)


class InvoiceAdminTests(BillingBase):
    def setUp(self):
        super().setUp()
        with self.captureOnCommitCallbacks(execute=True):
            self.invoice = services.issue_invoice(self.institution, [("Standard plan", 1, 55_000)])
        self.client.force_authenticate(make_user(User.Role.ADMIN))

    def test_numbers_run_in_order(self):
        second = services.issue_invoice(self.institution, [("Minutes used", 1, 1000)])
        self.assertEqual(int(second.number[-4:]), int(self.invoice.number[-4:]) + 1)

    def test_no_vat_is_charged(self):
        self.assertEqual((self.invoice.vat_percent, self.invoice.vat_amount, self.invoice.total), (0, 0, 55_000))

    def test_withholding_tax_is_6_percent_rounded(self):
        self.assertEqual(services.wht_for(55_000), 3_300)
        self.assertEqual(services.wht_for(9), 1)  # 0.54 rounds up

    def test_paid_with_withholding_tax_and_the_certificate_later(self):
        url = reverse("billing-admin-mark-paid", args=[self.invoice.pk])
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                url, {"reference": "FT9", "amount_received": 51_700, "wht_amount": 3_300}, format="json"
            )
        self.assertEqual(response.data["status"], Invoice.Status.PAID)
        self.assertEqual((response.data["amount_received"], response.data["wht_amount"]), (51_700, 3_300))
        self.assertTrue(response.data["wht_certificate_due"])
        receipt = next(m for m in mail.outbox if m.subject.startswith("Payment received"))
        self.assertIn("UGX 3,300 withholding tax (certificate still to come)", receipt.body)
        self.assertIn("Please send us the withholding tax certificate", receipt.body)

        due = self.client.get(reverse("billing-admin-invoices"), {"status": "wht_due"}).data
        self.assertEqual([i["number"] for i in due], [self.invoice.number])

        added = self.client.post(
            reverse("billing-admin-wht-certificate", args=[self.invoice.pk]),
            {"certificate": "WHT-12345"},
            format="json",
        )
        self.assertEqual(added.data["wht_certificate"], "WHT-12345")
        self.assertFalse(added.data["wht_certificate_due"])
        self.assertEqual(self.client.get(reverse("billing-admin-invoices"), {"status": "wht_due"}).data, [])
        self.assertTrue(AuditLog.objects.filter(event=AuditLog.Event.INVOICE_WHT_CERTIFICATE).exists())
        self.invoice.refresh_from_db()
        self.assertTrue(pdf.invoice_pdf(self.invoice).startswith(b"%PDF-"))

    def test_the_bank_payment_and_withholding_tax_must_make_the_total(self):
        url = reverse("billing-admin-mark-paid", args=[self.invoice.pk])
        body = {"reference": "FT9", "amount_received": 50_000, "wht_amount": 3_300}
        response = self.client.post(url, body, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("must add up to the invoice total, UGX 55,000", response.data["detail"])

    def test_the_payment_date_can_be_a_day_or_two_back_but_not_in_the_future(self):
        url = reverse("billing-admin-mark-paid", args=[self.invoice.pk])
        tomorrow = timezone.localdate() + timedelta(days=1)
        refused = self.client.post(url, {"reference": "FT9", "paid_on": str(tomorrow)}, format="json")
        self.assertIn("cannot be in the future", refused.data["detail"])

        Invoice.objects.filter(pk=self.invoice.pk).update(issued_at=timezone.now() - timedelta(days=5))
        yesterday = timezone.localdate() - timedelta(days=1)
        response = self.client.post(url, {"reference": "FT9", "paid_on": str(yesterday)}, format="json")
        self.assertEqual(timezone.localdate(timezone.datetime.fromisoformat(response.data["paid_at"])), yesterday)

    def test_paid_in_full_by_bank_by_default(self):
        url = reverse("billing-admin-mark-paid", args=[self.invoice.pk])
        response = self.client.post(url, {"reference": "FT9"}, format="json")
        self.assertEqual((response.data["amount_received"], response.data["wht_amount"]), (55_000, 0))
        self.assertFalse(response.data["wht_certificate_due"])

    def test_a_certificate_only_for_an_invoice_paid_with_withholding_tax(self):
        url = reverse("billing-admin-wht-certificate", args=[self.invoice.pk])
        self.assertEqual(self.client.post(url, {"certificate": "X"}, format="json").status_code, 400)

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
        invoice = services.issue_invoice(self.institution, [("Standard plan", 1, 55_000)])
        self.assertEqual((invoice.bill_to_name, invoice.bill_to_tin), ("Mulago Hospital", "1001234567"))

    def test_placeholder_company_details_are_reported(self):
        self.assertTrue(company.is_placeholder())
        self.assertIn("TIN", company.missing_details())
        with override_settings(**REAL_COMPANY):
            self.assertFalse(company.is_placeholder())

    def test_the_invoice_pdf_downloads(self):
        invoice = services.issue_invoice(self.institution, [("Standard plan", 1, 55_000), ("Free trial calls", 1, 0)])
        response = self.client.get(reverse("billing-invoice-pdf", args=[invoice.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertTrue(response.content.startswith(b"%PDF-"))

    def test_paid_and_cancelled_invoices_render(self):
        invoice = services.issue_invoice(self.institution, [("Standard plan", 1, 55_000)])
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
        self.assertTrue(self.client.get(url, {"plan": self.standard.pk}).content.startswith(b"%PDF-"))
        self.assertEqual(self.client.get(url, {"plan": "x"}).status_code, 400)

    def test_the_admin_sees_which_company_details_are_missing(self):
        self.client.force_authenticate(make_user(User.Role.ADMIN))
        data = self.client.get(reverse("billing-admin-company")).data
        self.assertTrue(data["placeholder"])
        self.assertEqual(data["tin"], "1000000000")


class RecordsTests(BillingBase):
    def test_closed_months_are_kept(self):
        sub = self.on_plan(self.standard)
        services.sweep(now=sub.current_period_end + timedelta(minutes=1))
        self.assertEqual(sub.closed_windows.count(), 1)
        self.assertEqual(SessionCharge.objects.count(), 0)
