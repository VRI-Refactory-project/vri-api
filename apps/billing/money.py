"""SignConnect's accounts (the pool): what is in each one, from the money recorded going in and out.

Every payment in or out is recorded against the account it went through (MoneyMovement): an invoice paid
(Record payment, "Paid to"), a Deaf user's top-up (WALLET_TOPUP_ACCOUNT), a payout sent (the Payouts page,
"Sent from"), and money moved between the accounts. An administrator enters each account's balance once,
from the statement, to start from (the opening balance). The balance of an account is the sum.
"""

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from apps.audit import services as audit
from apps.audit.models import AuditLog

from .models import MoneyAccount, MoneyMovement, SessionCharge

Kind = MoneyMovement.Kind


class MoneyError(Exception):
    """Something an administrator asked for that cannot be done (the message says why)."""


def ugx(amount):
    return f"UGX {amount:,}"


def record(account, kind, amount, *, occurred_on=None, reference="", description="", invoice=None,
           wallet_entry=None, user=None):
    """Write one movement. Nothing is written for 0."""
    if not amount:
        return None
    return MoneyMovement.objects.create(
        account=account,
        kind=kind,
        amount=amount,
        occurred_on=occurred_on or timezone.localdate(),
        reference=(reference or "")[:100],
        description=(description or "")[:200],
        invoice=invoice,
        wallet_entry=wallet_entry,
        created_by=user,
    )


def balances():
    """{account: whole UGX} for every account (0 when nothing is recorded yet)."""
    totals = dict(MoneyMovement.objects.values_list("account").annotate(total=Sum("amount")))
    return {account: totals.get(account, 0) or 0 for account in MoneyAccount.values}


def opening_balances():
    return {m.account: m for m in MoneyMovement.objects.filter(kind=Kind.OPENING_BALANCE)}


def set_opening_balance(account, amount, occurred_on, user, *, request=None):
    """The balance on the statement to start from. Entered once per account; entering it again corrects it."""
    if account not in MoneyAccount.values:
        raise MoneyError("Choose the bank account or the Airtel merchant account.")
    if amount < 0:
        raise MoneyError("An opening balance cannot be negative.")
    if occurred_on > timezone.localdate():
        raise MoneyError("The date cannot be in the future.")
    with transaction.atomic():
        MoneyMovement.objects.filter(account=account, kind=Kind.OPENING_BALANCE).delete()
        movement = record(
            account,
            Kind.OPENING_BALANCE,
            amount,
            occurred_on=occurred_on,
            description=f"Balance on the statement on {occurred_on:%d %b %Y}",
            user=user,
        )
        audit.record(
            AuditLog.Event.MONEY_OPENING_BALANCE,
            user,
            request,
            details={"account": account, "amount": amount, "date": occurred_on.isoformat()},
        )
    return movement


def transfer(from_account, to_account, amount, *, charge=0, occurred_on=None, reference="", user=None,
             request=None):
    """Money moved from one account to the other. The charge, if any, is taken from the account it left."""
    if from_account == to_account or {from_account, to_account} - set(MoneyAccount.values):
        raise MoneyError("Choose two different accounts.")
    if amount <= 0:
        raise MoneyError("Enter the amount moved.")
    if charge < 0:
        raise MoneyError("A charge cannot be negative.")
    occurred_on = occurred_on or timezone.localdate()
    if occurred_on > timezone.localdate():
        raise MoneyError("The date cannot be in the future.")
    to_label, from_label = MoneyAccount(to_account).label, MoneyAccount(from_account).label
    with transaction.atomic():
        out = record(from_account, Kind.TRANSFER_OUT, -amount, occurred_on=occurred_on, reference=reference,
                     description=f"Moved to the {to_label.lower()}", user=user)
        record(to_account, Kind.TRANSFER_IN, amount, occurred_on=occurred_on, reference=reference,
               description=f"Moved from the {from_label.lower()}", user=user)
        record(from_account, Kind.TRANSFER_CHARGE, -charge, occurred_on=occurred_on, reference=reference,
               description=f"Charge for moving {ugx(amount)}", user=user)
        audit.record(
            AuditLog.Event.MONEY_TRANSFER,
            user,
            request,
            details={"from": from_account, "to": to_account, "amount": amount, "charge": charge},
        )
    return out


def invoice_paid(invoice, user):
    """Record Record payment's bank (or Airtel) part in the account it arrived in."""
    if invoice.amount_received and invoice.paid_to:
        record(
            invoice.paid_to,
            Kind.INVOICE_PAYMENT,
            invoice.amount_received,
            occurred_on=timezone.localdate(invoice.paid_at),
            reference=invoice.paid_reference,
            description=f"{invoice.number}, {invoice.bill_to_name}",
            invoice=invoice,
            user=user,
        )


def topup_received(entry):
    """A Deaf user's mobile money top-up arrived (in WALLET_TOPUP_ACCOUNT)."""
    from django.conf import settings

    record(
        settings.WALLET_TOPUP_ACCOUNT,
        Kind.TOPUP,
        entry.amount,
        occurred_on=timezone.localdate(entry.completed_at),
        reference=entry.provider_ref or entry.reference,
        description=f"Top-up, {entry.user.full_name}",
        wallet_entry=entry,
    )


def payout_sent(entry, account, user=None):
    """A payout left `account`: the whole amount asked for (what was sent, plus the charge for sending it)."""
    record(
        account,
        Kind.PAYOUT,
        entry.amount,  # already negative
        occurred_on=timezone.localdate(entry.completed_at),
        reference=entry.provider_ref or entry.reference,
        description=f"Payout, {entry.user.full_name}"
        + (f" (charge {ugx(entry.transfer_charge)})" if entry.transfer_charge else ""),
        wallet_entry=entry,
        user=user,
    )


def _owed(role, now):
    """What SignConnect holds for people with `role`: their settled wallet money (earnings or top-ups less what
    was already paid out or spent). A payout still waiting to be sent is in it: the money has not left yet."""
    from apps.wallet.models import WalletEntry

    entries = WalletEntry.objects.filter(user__role=role)
    completed = entries.filter(status=WalletEntry.Status.COMPLETED)
    return {
        "total": completed.aggregate(total=Sum("amount"))["total"] or 0,
        "waiting_payouts": -(
            entries.filter(kind=WalletEntry.Kind.PAYOUT, status=WalletEntry.Status.PENDING).aggregate(
                total=Sum("amount")
            )["total"]
            or 0
        ),
    }


def month_bounds(month):
    """(first day, first day of the next month) of the month `month` (a date in it)."""
    from datetime import date

    start = date(month.year, month.month, 1)
    end = date(start.year + (start.month == 12), start.month % 12 + 1, 1)
    return start, end


def _paid_to_text(user):
    """Where the person's payouts go, shortened: "MTN MoMo ·· 4417", "Bank · Stanbic ·· 2208"."""
    from apps.wallet.models import WalletEntry

    last = (
        WalletEntry.objects.filter(user=user, kind=WalletEntry.Kind.PAYOUT)
        .exclude(status=WalletEntry.Status.FAILED)
        .order_by("-created_at", "-id")
        .first()
    )
    if last and last.bank_details:
        return f"Bank · {last.bank_details.split(',')[0].split(':')[0]} ·· {last.bank_details[-4:]}"
    if last and last.phone_number:
        network = "Airtel Money" if last.network == "AIRTEL" else "MTN MoMo"
        return f"{network} ·· {last.phone_number[-4:]}"
    account = getattr(user, "bank_account", None)
    if account is not None:
        return f"Bank · {account.bank_name} ·· {account.account_number[-4:]}"
    return ""


def _interpreters(now, start, end):
    """What each interpreter is owed now (available now, pending), their calls in the month, where they are paid."""
    from django.contrib.auth import get_user_model

    from apps.wallet import services as wallet
    from apps.wallet.models import WalletEntry

    User = get_user_model()
    rows = []
    people = User.objects.filter(
        role=User.Role.INTERPRETER, wallet_entries__kind=WalletEntry.Kind.SESSION_EARNING
    ).distinct()
    for person in people:
        money = wallet.balance(person)
        calls = (
            SessionCharge.objects.filter(interpreter=person, ended_at__date__gte=start, ended_at__date__lt=end)
            .count()
        )
        if not (money["available"] or money["pending"] or calls):
            continue
        rows.append(
            {
                "id": person.pk,
                "name": person.full_name,
                "calls": calls,
                "available": max(0, money["available"]),
                "pending": money["pending"],
                "paid_to": _paid_to_text(person),
            }
        )
    rows.sort(key=lambda r: (-r["available"], -r["pending"], r["name"]))
    return rows


def _unpaid_invoices(now):
    """Each unpaid invoice, with the interpreters' earnings waiting on it (those of the month it closes)."""
    from apps.wallet.models import WalletEntry

    from .models import Invoice

    rows = []
    today = timezone.localdate(now)
    for invoice in Invoice.objects.filter(status__in=(Invoice.Status.ISSUED, Invoice.Status.OVERDUE)).select_related(
        "institution"
    ).order_by("due_date", "id"):
        share = 0
        window = getattr(invoice, "usage_window", None)
        if window is not None:
            share = (
                WalletEntry.objects.filter(
                    kind=WalletEntry.Kind.SESSION_EARNING,
                    status=WalletEntry.Status.PENDING,
                    service_request__charge__institution=invoice.institution,
                    service_request__charge__ended_at__gte=window.window_start,
                    service_request__charge__ended_at__lt=window.window_end,
                ).aggregate(total=Sum("amount"))["total"]
                or 0
            )
            label = f"{timezone.localtime(window.window_start):%b} minutes"
        else:
            label = invoice.get_kind_display()
        rows.append(
            {
                "id": invoice.pk,
                "institution": invoice.bill_to_name or invoice.institution.organisation_name,
                "number": invoice.number,
                "label": label,
                "due_date": invoice.due_date,
                "status": invoice.status,
                "days_overdue": max(0, (today - invoice.due_date).days) if invoice.status == "overdue" else 0,
                "amount": invoice.total,
                "interpreters_share": share,
            }
        )
    return rows


def _share_sources(start, end):
    """Where SignConnect's share comes from in the month: plan fees invoiced, and the margin on calls (what the
    calls were charged less what the interpreters earned)."""
    from .models import Invoice, InvoiceLine, Plan

    names = list(Plan.objects.values_list("name", flat=True))
    fees = 0
    lines = InvoiceLine.objects.filter(
        invoice__issued_at__date__gte=start, invoice__issued_at__date__lt=end
    ).exclude(invoice__status=Invoice.Status.CANCELLED)
    for line in lines:
        if any(line.description.startswith(f"{name} plan,") for name in names):
            fees += line.quantity * line.unit_price
    calls = SessionCharge.objects.filter(ended_at__date__gte=start, ended_at__date__lt=end)
    institution_value = sum(
        c.units * c.plan_rate for c in calls.filter(payer=SessionCharge.Payer.INSTITUTION)
    )
    institution_pay = calls.filter(payer=SessionCharge.Payer.INSTITUTION).aggregate(
        total=Sum("interpreter_earning")
    )["total"] or 0
    deaf = calls.filter(payer=SessionCharge.Payer.DEAF_USER).aggregate(
        charged=Sum("amount_due"), paid=Sum("interpreter_earning")
    )
    institution_margin = institution_value - institution_pay
    return {
        "plan_fees": fees,
        "institution_minutes": institution_margin,
        "institution_margin_percent": round(institution_margin * 100 / institution_value) if institution_value else 0,
        "deaf_calls": (deaf["charged"] or 0) - (deaf["paid"] or 0),
    }


def _month_totals(start, end):
    """Money in and out of the accounts in [start, end), by kind. Opening balances and moves between the two
    accounts are left out (the charge for a move is money out)."""
    from .models import Invoice

    month = MoneyMovement.objects.filter(occurred_on__gte=start, occurred_on__lt=end)
    flows = month.exclude(kind__in=(Kind.OPENING_BALANCE, Kind.TRANSFER_IN, Kind.TRANSFER_OUT))

    def part(kind, **filters):
        rows = flows.filter(kind=kind, **filters)
        return {
            "amount": abs(rows.aggregate(total=Sum("amount"))["total"] or 0),
            "count": rows.count(),
            "accounts": sorted({MoneyAccount(a).label for a in rows.values_list("account", flat=True)}),
        }

    payouts = flows.filter(kind=Kind.PAYOUT)
    to_interpreters = payouts.filter(wallet_entry__user__role="interpreter")
    interpreters = part(Kind.PAYOUT, wallet_entry__user__role="interpreter")
    interpreters["people"] = to_interpreters.values("wallet_entry__user").distinct().count()
    paid = Invoice.objects.filter(status=Invoice.Status.PAID, paid_at__date__gte=start, paid_at__date__lt=end)
    money_in = sum(v for v in flows.filter(amount__gt=0).values_list("amount", flat=True))
    money_out = -sum(v for v in flows.filter(amount__lt=0).values_list("amount", flat=True))
    return {
        "money_in": money_in,
        "money_out": money_out,
        "invoice_payments": part(Kind.INVOICE_PAYMENT),
        "topups": part(Kind.TOPUP),
        "wht_withheld": paid.aggregate(total=Sum("wht_amount"))["total"] or 0,
        "interpreter_payouts": interpreters,
        "refunds": part(Kind.PAYOUT, wallet_entry__user__role="deaf_hoh"),
        "charges": part(Kind.TRANSFER_CHARGE),
        "opening_in_month": month.filter(kind=Kind.OPENING_BALANCE).aggregate(total=Sum("amount"))["total"] or 0,
    }


def pool(now=None, month=None):
    """The Pool tab (the agreed mockup): what the accounts hold now and whose money it is, the payouts due, the
    chosen month's money in and out and how the balance moved, what is still to come in, what each interpreter
    is owed, and where SignConnect's share comes from."""
    from datetime import timedelta

    from django.contrib.auth import get_user_model

    from apps.wallet.models import WalletEntry

    from .models import Invoice

    User = get_user_model()
    now = now or timezone.now()
    today = timezone.localdate(now)
    start, end = month_bounds(month or today)
    held = balances()
    total_held = sum(held.values())
    interpreters = _owed(User.Role.INTERPRETER, now)
    deaf = _owed(User.Role.DEAF_HOH, now)
    own = total_held - interpreters["total"] - deaf["total"]

    totals = _month_totals(start, end)
    before = MoneyMovement.objects.filter(occurred_on__lt=start).aggregate(total=Sum("amount"))["total"] or 0
    held_at_start = before + totals.pop("opening_in_month")
    held_at_end = held_at_start + totals["money_in"] - totals["money_out"]

    waiting = WalletEntry.objects.filter(kind=WalletEntry.Kind.PAYOUT, status=WalletEntry.Status.PENDING)
    soon = (
        WalletEntry.objects.filter(
            user__role=User.Role.INTERPRETER,
            status=WalletEntry.Status.COMPLETED,
            amount__gt=0,
            available_at__gt=now,
            available_at__lte=now + timedelta(days=14),
        ).aggregate(total=Sum("amount"))["total"]
        or 0
    )
    waiting_amount = interpreters["waiting_payouts"] + deaf["waiting_payouts"]
    due = waiting_amount + soon
    airtel = held[MoneyAccount.AIRTEL]
    unpaid = _unpaid_invoices(now)
    opening = opening_balances()
    months = []
    first = MoneyMovement.objects.order_by("occurred_on").values_list("occurred_on", flat=True).first()
    cursor = month_bounds(first or today)[0]
    while cursor <= today:
        months.append(cursor)
        cursor = month_bounds(cursor)[1]
    return {
        "as_of": now,
        "month": start,
        "months": months[-12:],
        "accounts": [
            {
                "account": account,
                "label": label,
                "balance": held[account],
                "opening_balance": (
                    {"amount": opening[account].amount, "date": opening[account].occurred_on}
                    if account in opening
                    else None
                ),
            }
            for account, label in MoneyAccount.choices
        ],
        "held": total_held,
        "opening_balances_set": len(opening) == len(MoneyAccount.values),
        "whose": {"interpreters": interpreters["total"], "deaf_users": deaf["total"], "signconnect": own},
        # Less in the accounts than is owed to people: money is missing from the records or the accounts.
        "short_by": max(0, -own),
        "payouts": {
            "waiting_count": waiting.count(),
            "waiting_people": waiting.values("user").distinct().count(),
            "waiting_amount": waiting_amount,
            "withdrawable_within_14_days": soon,
            "due": due,
            # After paying everything due, the accounts keep this (negative: they cannot cover it).
            "keeps_after": total_held - due,
            # Mobile money payouts go from the Airtel merchant account: what to move into it from the bank first.
            "move_to_airtel": max(0, due - airtel),
        },
        "this_month": {"from": start, "to": end - timedelta(days=1), **totals},
        "balance_moved": {"start": held_at_start, "end": held_at_end},
        "certificates_due": Invoice.objects.filter(status=Invoice.Status.PAID, wht_amount__gt=0, wht_certificate="")
        .count(),
        "coming_in": {
            "unpaid_invoices": sum(r["amount"] for r in unpaid),
            "unpaid_count": len(unpaid),
            "interpreters_share": (
                WalletEntry.objects.filter(
                    kind=WalletEntry.Kind.SESSION_EARNING, status=WalletEntry.Status.PENDING, amount__gt=0
                ).aggregate(total=Sum("amount"))["total"]
                or 0
            ),
            "invoices": unpaid,
        },
        "interpreters": _interpreters(now, start, end),
        "share_sources": _share_sources(start, end),
    }


def export_xlsx(month):
    """Export for accountant: the month's money in and out of both accounts, laid out like a bank statement
    (an Excel file): opening balance, one row per movement with a running balance, then the totals and the
    closing balance."""
    from datetime import timedelta

    from django.conf import settings

    from . import xlsx

    start, end = month_bounds(month)
    last = end - timedelta(days=1)
    opening = MoneyMovement.objects.filter(occurred_on__lt=start).aggregate(total=Sum("amount"))["total"] or 0
    movements = list(MoneyMovement.objects.filter(occurred_on__gte=start, occurred_on__lt=end).order_by(
        "occurred_on", "id"
    ))
    B = xlsx.BOLD
    rows = [
        [(f"{settings.SIGNCONNECT_COMPANY_NAME}: money in and out, {start:%B %Y}", xlsx.TITLE)],
        [f"Bank account and Airtel merchant account, {start.day} {start:%b %Y} to {last.day} {last:%b %Y}. "
         "Opening balances and moves between the two accounts are listed but not counted as money in or out."],
        [],
        [(h, xlsx.HEADING) for h in
         ("Date", "Account", "What", "Description", "Reference", "Money in (UGX)", "Money out (UGX)",
          "Balance (UGX)")],
        [start, ("Both", B), ("Opening balance", B), "", "", "", "", (opening, xlsx.BOLD_NUMBER)],
    ]
    balance, money_in, money_out = opening, 0, 0
    for m in movements:
        balance += m.amount
        counted = m.kind not in (Kind.OPENING_BALANCE, Kind.TRANSFER_IN, Kind.TRANSFER_OUT)
        if counted and m.amount > 0:
            money_in += m.amount
        if counted and m.amount < 0:
            money_out -= m.amount
        rows.append([
            m.occurred_on,
            m.get_account_display(),
            m.get_kind_display(),
            m.description,
            m.reference,
            m.amount if m.amount > 0 else "",
            -m.amount if m.amount < 0 else "",
            balance,
        ])
    if not movements:
        rows.append(["", "", "Nothing recorded this month"])
    rows += [
        [],
        ["", "", ("Money in and out this month", B), "", "", (money_in, xlsx.BOLD_NUMBER),
         (money_out, xlsx.BOLD_NUMBER), ""],
        [last, ("Both", B), ("Closing balance", B), "", "", "", "", (balance, xlsx.BOLD_NUMBER)],
    ]
    return xlsx.workbook(f"{start:%B %Y}", rows, widths=(13, 17, 26, 42, 18, 16, 16, 16))
