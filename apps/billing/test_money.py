"""Batch B, part 1: which of SignConnect's accounts money goes through (the pool's ledger).

Invoices paid to the bank or the Airtel merchant account, Deaf users' top-ups, payouts sent from an account
(to mobile money or a bank account, the transfer charge borne by the person), money moved between the
accounts, and the opening balances entered from the statements."""

from datetime import date, timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.audit.models import AuditLog
from apps.institutions.test_staff import make_institution
from apps.wallet import services as wallet
from apps.wallet.models import BankAccount, WalletEntry
from apps.wallet.test_wallet import FakeProvider, Verification, entry, make_user

from . import charging, company, money, services
from .models import MoneyAccount, MoneyMovement
from .test_charging import ChargingBase

User = get_user_model()
BANK, AIRTEL = MoneyAccount.BANK, MoneyAccount.AIRTEL


class MoneyBase(APITestCase):
    def setUp(self):
        self.admin = make_user("0700000901", "Ada Admin", role=User.Role.ADMIN)
        self.joy = make_user(
            "0700000902", "Joy Interpreter", role=User.Role.INTERPRETER
        )
        self.client.force_authenticate(self.admin)

    def invoice(self, amount=100_000):
        if not hasattr(self, "institution"):
            self.institution = make_institution(
                "0700000903", "Mulago Hospital"
            ).institution_staff.institution
        return services.issue_invoice(self.institution, [("Minutes used", 1, amount)])


class InvoicePaymentTests(MoneyBase):
    def test_a_payment_is_recorded_in_the_account_it_arrived_in(self):
        invoice = services.mark_paid(
            self.invoice(), "AM-123", self.admin, paid_to=AIRTEL
        )
        movement = MoneyMovement.objects.get(invoice=invoice)
        self.assertEqual(
            (movement.account, movement.kind, movement.amount),
            (AIRTEL, "invoice_payment", 100_000),
        )
        self.assertEqual(money.balances(), {BANK: 0, AIRTEL: 100_000})
        self.assertIn(
            "by Airtel Money to our merchant account", services.payment_text(invoice)
        )

    def test_the_bank_is_the_default_and_withholding_tax_never_reaches_an_account(self):
        invoice = services.mark_paid(
            self.invoice(), "FT1", self.admin, wht_amount=6_000
        )
        self.assertEqual(invoice.paid_to, BANK)
        self.assertEqual(money.balances(), {BANK: 94_000, AIRTEL: 0})

    def test_record_payment_takes_the_account(self):
        invoice = self.invoice()
        response = self.client.post(
            reverse("billing-admin-mark-paid", args=[invoice.pk]),
            {"reference": "AM-9", "paid_to": "airtel_merchant"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["paid_to"], "airtel_merchant")
        self.assertEqual(money.balances()[AIRTEL], 100_000)


class OpeningBalanceTests(MoneyBase):
    def post(self, **body):
        return self.client.post(
            reverse("billing-admin-opening-balance"), body, format="json"
        )

    def test_an_opening_balance_is_entered_once_and_entering_it_again_corrects_it(self):
        day = timezone.localdate() - timedelta(days=3)
        self.assertEqual(
            self.post(account="bank", amount=4_000_000, date=day).status_code,
            status.HTTP_200_OK,
        )
        response = self.post(account="bank", amount=4_150_000, date=day)
        self.assertEqual(response.data["accounts"][0]["balance"], 4_150_000)
        self.assertEqual(
            response.data["accounts"][0]["opening_balance"]["amount"], 4_150_000
        )
        self.assertEqual(
            MoneyMovement.objects.filter(kind="opening_balance").count(), 1
        )
        self.assertEqual(
            AuditLog.objects.filter(event=AuditLog.Event.MONEY_OPENING_BALANCE).count(),
            2,
        )

    def test_it_cannot_be_negative_or_in_the_future(self):
        self.assertEqual(
            self.post(account="bank", amount=-1, date=date(2026, 12, 1)).status_code,
            400,
        )
        tomorrow = timezone.localdate() + timedelta(days=1)
        self.assertEqual(
            self.post(account="bank", amount=5, date=tomorrow).status_code, 400
        )

    def test_only_signconnect_administrators(self):
        self.client.force_authenticate(self.joy)
        self.assertEqual(
            self.post(account="bank", amount=1, date=date(2026, 12, 1)).status_code, 403
        )
        self.assertEqual(
            self.client.get(reverse("billing-admin-money")).status_code, 403
        )


class TransferTests(MoneyBase):
    def post(self, **body):
        return self.client.post(reverse("billing-admin-transfer"), body, format="json")

    def test_money_moved_between_the_accounts_with_the_charge_taken_from_where_it_left(
        self,
    ):
        money.set_opening_balance(BANK, 4_150_000, timezone.localdate(), self.admin)
        response = self.post(
            from_account="bank",
            to_account="airtel_merchant",
            amount=1_700_000,
            charge=10_000,
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(
            money.balances(), {BANK: 4_150_000 - 1_710_000, AIRTEL: 1_700_000}
        )
        self.assertTrue(
            AuditLog.objects.filter(event=AuditLog.Event.MONEY_TRANSFER).exists()
        )
        listing = self.client.get(reverse("billing-admin-money")).data
        self.assertEqual(
            {m["kind"] for m in listing["movements"]},
            {"opening_balance", "transfer_out", "transfer_in", "transfer_charge"},
        )

    def test_the_two_accounts_must_differ(self):
        self.assertEqual(
            self.post(from_account="bank", to_account="bank", amount=5).status_code, 400
        )


@override_settings(WALLET_TOPUP_ACCOUNT="airtel_merchant")
class TopUpTests(MoneyBase):
    def test_a_deaf_users_top_up_lands_in_the_airtel_merchant_account_once(self):
        irene = make_user("0700000904", "Irene Deaf")
        topup = entry(
            irene,
            20_000,
            status=WalletEntry.Status.PENDING,
            kind=WalletEntry.Kind.TOPUP,
            ref="topup-1",
        )
        with mock.patch(
            "apps.wallet.services.get_provider", return_value=FakeProvider()
        ):
            paid = Verification("successful", Decimal(20_000), "UGX", "PP-1")
            wallet.settle_topup(topup.reference, paid)
            wallet.settle_topup(topup.reference, paid)  # the webhook arrives twice
        movement = MoneyMovement.objects.get(wallet_entry=topup)
        self.assertEqual(
            (movement.account, movement.amount, movement.kind),
            (AIRTEL, 20_000, "topup"),
        )


class PayoutTests(MoneyBase):
    def setUp(self):
        super().setUp()
        entry(self.joy, 150_000, kind=WalletEntry.Kind.SESSION_EARNING)

    def ask(self, **body):
        self.client.force_authenticate(self.joy)
        return self.client.post(reverse("wallet:payout-create"), body, format="json")

    def complete(self, payout, **body):
        self.client.force_authenticate(self.admin)
        return self.client.post(
            reverse("administration:admin-payout-complete", args=[payout.pk]),
            body,
            format="json",
        )

    def save_bank(self):
        self.client.force_authenticate(self.joy)
        return self.client.put(
            reverse("wallet:bank-account"),
            {
                "bank_name": "Stanbic",
                "account_name": "Joy Nakato",
                "account_number": "9030012345678",
                "branch": "Kampala Road",
            },
            format="json",
        )

    def test_bank_details_are_saved_and_read_back(self):
        self.client.force_authenticate(self.joy)
        self.assertIsNone(self.client.get(reverse("wallet:bank-account")).data)
        self.assertEqual(self.save_bank().status_code, status.HTTP_200_OK)
        self.assertEqual(
            self.client.get(reverse("wallet:bank-account")).data["account_number"],
            "9030012345678",
        )
        bad = self.client.put(
            reverse("wallet:bank-account"),
            {"bank_name": "Stanbic", "account_name": "Joy", "account_number": "abc"},
            format="json",
        )
        self.assertEqual(bad.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_payout_to_a_bank_needs_saved_bank_details(self):
        self.assertEqual(
            self.ask(amount=100_000, method="bank").status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.save_bank()
        response = self.ask(amount=100_000, method="bank")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        payout = WalletEntry.objects.get(pk=response.data["id"])
        self.assertEqual(
            payout.bank_details, BankAccount.objects.get(user=self.joy).summary()
        )
        self.assertEqual((payout.network, payout.phone_number), ("", ""))

    def test_mobile_money_still_needs_the_network(self):
        self.assertEqual(
            self.ask(amount=10_000).status_code, status.HTTP_400_BAD_REQUEST
        )
        self.assertEqual(
            self.ask(amount=10_000, network="MTN").status_code, status.HTTP_201_CREATED
        )

    def test_marking_it_sent_records_the_account_and_the_interpreter_bears_the_charge(
        self,
    ):
        self.save_bank()
        payout = WalletEntry.objects.get(
            pk=self.ask(amount=100_000, method="bank").data["id"]
        )
        response = self.complete(
            payout,
            sent_from="airtel_merchant",
            transfer_charge=1_500,
            provider_ref="TX9",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            (response.data["sent_from"], response.data["transfer_charge"]),
            ("airtel_merchant", 1_500),
        )
        self.assertEqual(response.data["method"], "bank")
        self.assertEqual(
            money.balances()[AIRTEL], -100_000
        )  # the whole amount left the account
        note = self.joy.notifications.get(title="Payout sent")
        self.assertIn("UGX 98,500 was sent to your bank account", note.body)
        self.assertIn("UGX 1,500 was charged", note.body)
        self.assertEqual(
            wallet.balance(self.joy)["available"], 50_000
        )  # 100,000 asked for, charge included

    def test_it_must_say_which_account_and_a_charge_cannot_swallow_the_payout(self):
        payout = WalletEntry.objects.get(
            pk=self.ask(amount=10_000, network="MTN").data["id"]
        )
        self.assertEqual(self.complete(payout).status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self.complete(payout, sent_from="bank", transfer_charge=10_000).status_code,
            400,
        )
        self.assertFalse(MoneyMovement.objects.exists())
        payout.refresh_from_db()
        self.assertEqual(payout.status, WalletEntry.Status.PENDING)

    def test_a_rejected_payout_moves_no_money(self):
        payout = WalletEntry.objects.get(
            pk=self.ask(amount=10_000, network="MTN").data["id"]
        )
        self.client.post(
            reverse("administration:admin-payout-reject", args=[payout.pk]),
            {},
            format="json",
        )
        self.assertFalse(MoneyMovement.objects.exists())


class MerchantDetailsTests(MoneyBase):
    @override_settings(
        SIGNCONNECT_AIRTEL_MERCHANT_CODE="", SIGNCONNECT_AIRTEL_MERCHANT_NAME=""
    )
    def test_the_merchant_code_is_a_placeholder_until_it_is_set(self):
        details = company.company_details()
        self.assertEqual(dict(details["airtel"])["Merchant code"], "000000")
        self.assertIn("Airtel merchant code", details["missing"])

    @override_settings(
        SIGNCONNECT_AIRTEL_MERCHANT_CODE="123456",
        SIGNCONNECT_AIRTEL_MERCHANT_NAME="SignConnect Ltd",
    )
    def test_the_real_merchant_details_are_printed(self):
        details = self.client.get(reverse("billing-admin-company")).data
        self.assertIn({"label": "Merchant code", "value": "123456"}, details["airtel"])
        self.assertNotIn("Airtel merchant code", details["missing"])


class PoolTests(MoneyBase):
    """The mockup's figures: 5.5M held, of which 3.06M is the interpreters', 620k Deaf users', 1.82M ours."""

    def setUp(self):
        super().setUp()
        today = timezone.localdate()
        money.set_opening_balance(BANK, 4_150_000, today, self.admin)
        money.set_opening_balance(AIRTEL, 1_350_000, today, self.admin)
        entry(self.joy, 2_060_000, kind=WalletEntry.Kind.SESSION_EARNING)
        soon = entry(
            self.joy,
            1_000_000,
            kind=WalletEntry.Kind.SESSION_EARNING,
            ref="earning-soon",
        )
        WalletEntry.objects.filter(pk=soon.pk).update(
            available_at=timezone.now() + timedelta(days=5)
        )
        entry(
            self.joy,
            1_640_000,
            status=WalletEntry.Status.PENDING,
            kind=WalletEntry.Kind.SESSION_EARNING,
            ref="earning-waiting",
        )
        wallet.request_payout(self.joy, 500_000, "256771234567", "MTN")
        entry(
            make_user("0700000905", "Olive Deaf"), 620_000, kind=WalletEntry.Kind.TOPUP
        )
        self.invoice(2_350_000)

    def test_what_the_accounts_hold_and_whose_it_is(self):
        data = self.client.get(reverse("billing-admin-pool")).data
        self.assertEqual(data["held"], 5_500_000)
        self.assertEqual(
            [a["balance"] for a in data["accounts"]], [4_150_000, 1_350_000]
        )
        self.assertTrue(data["opening_balances_set"])
        self.assertEqual(
            data["whose"],
            {
                "interpreters": 3_060_000,
                "deaf_users": 620_000,
                "signconnect": 1_820_000,
            },
        )
        self.assertEqual(data["short_by"], 0)
        coming = data["coming_in"]
        self.assertEqual(
            (
                coming["unpaid_invoices"],
                coming["unpaid_count"],
                coming["interpreters_share"],
            ),
            (2_350_000, 1, 1_640_000),
        )
        self.assertEqual(coming["invoices"][0]["amount"], 2_350_000)
        payouts = data["payouts"]
        self.assertEqual(
            (
                payouts["waiting_count"],
                payouts["waiting_amount"],
                payouts["withdrawable_within_14_days"],
            ),
            (1, 500_000, 1_000_000),
        )
        self.assertEqual(payouts["due"], 1_500_000)
        self.assertEqual(payouts["keeps_after"], 4_000_000)
        self.assertEqual(
            payouts["move_to_airtel"], 150_000
        )  # 1.5M due, the Airtel account holds 1.35M
        joy = next(r for r in data["interpreters"] if r["name"] == "Joy Interpreter")
        self.assertEqual(
            (joy["available"], joy["pending"]), (1_560_000, 2_640_000)
        )  # 2.06M less the 500k asked for
        self.assertEqual(joy["paid_to"], "MTN MoMo ·· 4567")

    def test_this_months_money_in_and_out_and_how_the_balance_moved(self):
        invoice = services.mark_paid(
            self.invoice(300_000), "AM-1", self.admin, paid_to=AIRTEL, wht_amount=18_000
        )
        payout = WalletEntry.objects.get(kind=WalletEntry.Kind.PAYOUT)
        wallet.complete_payout(
            payout.pk, sent_from=AIRTEL, transfer_charge=2_000, user=self.admin
        )
        money.transfer(BANK, AIRTEL, 1_000_000, charge=5_000, user=self.admin)
        data = money.pool()
        month = data["this_month"]
        self.assertEqual(
            month["invoice_payments"],
            {
                "amount": invoice.amount_received,
                "count": 1,
                "accounts": ["Airtel merchant"],
            },
        )
        self.assertEqual(month["wht_withheld"], 18_000)
        self.assertEqual(
            (
                month["interpreter_payouts"]["amount"],
                month["interpreter_payouts"]["people"],
            ),
            (500_000, 1),
        )
        self.assertEqual(month["charges"]["amount"], 5_000)
        self.assertEqual((month["money_in"], month["money_out"]), (282_000, 505_000))
        self.assertEqual(
            data["balance_moved"],
            {"start": 5_500_000, "end": 5_500_000 + 282_000 - 505_000},
        )
        self.assertEqual(data["balance_moved"]["end"], data["held"])
        self.assertEqual(data["certificates_due"], 1)

    def test_the_export_is_an_excel_statement_of_the_months_money(self):
        import io
        import zipfile
        from xml.dom import minidom

        services.mark_paid(self.invoice(300_000), "AM-1", self.admin, paid_to=AIRTEL)
        response = self.client.get(reverse("billing-admin-money-export"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response["Content-Type"],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        self.assertIn(".xlsx", response["Content-Disposition"])
        archive = zipfile.ZipFile(io.BytesIO(response.content))
        for name in archive.namelist():  # every part is well-formed XML
            minidom.parseString(archive.read(name))
        sheet = archive.read("xl/worksheets/sheet1.xml").decode()
        for text in (
            "Opening balance",
            "Invoice paid",
            "Money in and out this month",
            "Closing balance",
        ):
            self.assertIn(text, sheet)
        self.assertIn("<v>5800000</v>", sheet)  # the closing balance: 5.5M + 300k
        self.assertEqual(
            self.client.get(
                reverse("billing-admin-money-export"), {"month": "13-x"}
            ).status_code,
            400,
        )

    def test_it_warns_when_the_accounts_hold_less_than_is_owed(self):
        money.set_opening_balance(BANK, 0, timezone.localdate(), self.admin)
        data = money.pool()
        self.assertEqual(data["short_by"], 3_060_000 + 620_000 - 1_350_000)

    def test_only_signconnect_administrators(self):
        self.client.force_authenticate(self.joy)
        self.assertEqual(
            self.client.get(reverse("billing-admin-pool")).status_code, 403
        )


class CreditAndOverviewTests(ChargingBase):
    """Part 3 (Card F): minutes given back come off the month's charge; the Overview tab's figures."""

    def setUp(self):
        super().setUp()
        self.ops = make_user("0700000906", "Ops Admin", role=User.Role.ADMIN)
        self.client.force_authenticate(self.ops)

    def credit(self, **body):
        return self.client.post(
            reverse("billing-admin-credit", args=[self.institution.pk]),
            body,
            format="json",
        )

    def test_credited_minutes_come_off_the_months_charge_once(self):
        subscription = self.on_plan()  # Starter: every minute charged at 400
        self.use_up_trial()
        self.session(self.staff, minutes=20)
        self.assertEqual(
            self.credit(minutes=5, reason="Failed call on 3 Dec").status_code, 201
        )
        usage = charging.usage(self.institution)
        self.assertEqual(
            (usage["used"], usage["credited"], usage["extra"]), (20, 5, 15)
        )

        later = subscription.current_period_end + timedelta(minutes=1)
        services.sweep(now=later)
        invoice = self.institution.invoices.get(issued_at=later)
        lines = {
            line.description: (line.quantity, line.unit_price)
            for line in invoice.lines.all()
        }
        self.assertIn("Credit: 5 minutes (Failed call on 3 Dec)", lines)
        charged = [d for d in lines if d.startswith("Minutes used")]
        self.assertEqual(lines[charged[0]], (15, 400))
        self.assertIn("less 5 credited", charged[0])
        self.assertEqual(invoice.total, 15 * 400)
        self.assertEqual(
            charging.usage(self.institution, now=later)["credited"], 0
        )  # used up

    def test_a_credit_needs_minutes_and_a_reason_and_is_audited(self):
        self.on_plan()
        self.assertEqual(self.credit(minutes=0, reason="x").status_code, 400)
        self.assertEqual(self.credit(minutes=5, reason="  ").status_code, 400)
        self.assertEqual(self.credit(minutes=5, reason="Correction").status_code, 201)
        self.assertTrue(
            AuditLog.objects.filter(event=AuditLog.Event.MINUTES_CREDITED).exists()
        )
        self.client.force_authenticate(self.admin)  # an institution administrator
        self.assertEqual(self.credit(minutes=5, reason="Correction").status_code, 403)

    def test_the_overview_lists_each_institutions_month_and_the_revenue(self):
        self.on_plan()
        self.use_up_trial()
        self.session(self.staff, minutes=20)
        invoice = services.issue_invoice(self.institution, [("Minutes used", 10, 400)])
        services.mark_paid(invoice, "FT1", self.ops)
        services.issue_invoice(self.institution, [("Minutes used", 5, 400)])
        self.credit(minutes=3, reason="Failed call")

        data = self.client.get(reverse("billing-admin-overview")).data
        row = next(r for r in data["institutions"] if r["id"] == self.institution.pk)
        self.assertEqual(
            (row["plan"], row["used"], row["credited"], row["extra"]),
            ("Starter", 20, 3, 17),
        )
        self.assertEqual(
            (row["owed"], row["unpaid_count"], row["overdue"]), (2_000, 1, False)
        )
        self.assertIsNotNone(row["last_paid"])
        self.assertEqual(len(data["revenue"]), 6)
        this_month = data["revenue"][-1]
        self.assertEqual((this_month["invoiced"], this_month["paid"]), (6_000, 4_000))
        self.assertEqual(data["credits"][0]["minutes"], 3)
