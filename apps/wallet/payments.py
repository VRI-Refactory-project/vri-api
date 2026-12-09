"""What a Deaf user sees on My Payments: their saved mobile money numbers and what sessions cost.

Sessions are the source of the history. A session the person paid for themselves has a billing charge
(apps/billing/charging.py) and shows its outcome: free (a trial call with nothing to pay), pending,
successful or failed. Sessions charged before that have a charge in the wallet ledger instead. A session
with neither is "unbilled" (nothing has been asked of the person yet).
"""

from django.db import transaction
from django.db.models import Prefetch
from django.utils import timezone

from apps.service_requests.models import ServiceRequest
from apps.service_requests.serializers import session_duration_minutes

from .models import PaymentMethod, WalletEntry

MAX_HISTORY = 200


# --- saved mobile money numbers ---


def mask_number(digits):
    """256771234482 -> '+256 77• ••• 482': enough to recognise the number, not to copy it."""
    if len(digits) < 8:
        return "•••"
    return f"+{digits[:3]} {digits[3:5]}• ••• {digits[-3:]}"


def select_method(method):
    """Make this the one selected number (the others become unselected)."""
    with transaction.atomic():
        PaymentMethod.objects.filter(user=method.user, is_selected=True).exclude(
            pk=method.pk
        ).update(is_selected=False)
        if not method.is_selected:
            method.is_selected = True
            method.save(update_fields=["is_selected"])
    return method


def add_method(user, network, phone):
    """Save a number. The first one a person saves is selected straight away."""
    with transaction.atomic():
        first = not user.payment_methods.exists()
        return PaymentMethod.objects.create(
            user=user, network=network, phone_number=phone, is_selected=first
        )


def remove_method(method):
    """Delete a number. If it was the selected one, the oldest remaining number takes over."""
    with transaction.atomic():
        was_selected = method.is_selected
        user = method.user
        method.delete()
        if was_selected:
            successor = user.payment_methods.order_by("created_at", "id").first()
            if successor:
                select_method(successor)


# --- history and totals ---


def _provider(entry):
    return entry.network if entry else ""


def _billing_status(charge):
    """(status, amount) from a billing SessionCharge."""
    from apps.billing.models import SessionCharge

    Status = SessionCharge.PaymentStatus
    if charge.payment_status == Status.NOT_REQUIRED:
        return "free", 0
    return {Status.PAID: "successful", Status.FAILED: "failed"}.get(
        charge.payment_status, "pending"
    ), charge.amount_due


def _row(session, entries):
    """One line of the history for one completed session."""
    billed = getattr(session, "charge", None)
    if billed is not None and billed.deaf_user_id != session.requester_id:
        billed = None  # an institution paid: nothing for this person to pay
    charges = [e for e in entries if e.kind == WalletEntry.Kind.SESSION_CHARGE]
    refunded = any(
        e.kind == WalletEntry.Kind.ADJUSTMENT
        and e.amount > 0
        and e.status == WalletEntry.Status.COMPLETED
        for e in entries
    )
    # A retry can leave a failed attempt next to the one that worked: the one that worked wins.
    charge = next(
        (e for e in charges if e.status == WalletEntry.Status.COMPLETED),
        charges[0] if charges else None,
    )
    duration = session_duration_minutes(session)

    if billed is not None:
        status, amount = _billing_status(billed)
    elif charge is None:
        status, amount = "unbilled", None
    elif charge.status == WalletEntry.Status.COMPLETED:
        status = "refunded" if refunded else "successful"
        amount = abs(charge.amount)
    elif charge.status == WalletEntry.Status.FAILED:
        status, amount = "failed", abs(charge.amount)
    else:
        status, amount = "pending", abs(charge.amount)

    date = session.ended_at or session.assigned_at or session.created_at
    return {
        "id": session.pk,
        "description": (session.description or "").strip()
        or f"{session.get_specialisation_required_display()} interpretation",
        "date": date,
        "duration_minutes": duration,
        "category": session.specialisation_required,
        "category_label": session.get_specialisation_required_display(),
        "provider": billed.payment_network if billed is not None else _provider(charge),
        "amount": amount,
        "status": status,
        "free_minutes": billed.free_minutes if billed is not None else 0,
    }


def history(user):
    """The person's completed sessions, newest first, each with what it cost."""
    entries = Prefetch(
        "wallet_entries",
        queryset=WalletEntry.objects.filter(
            kind__in=[WalletEntry.Kind.SESSION_CHARGE, WalletEntry.Kind.ADJUSTMENT]
        ).order_by("-created_at", "-id"),
        to_attr="payment_entries",
    )
    sessions = (
        ServiceRequest.objects.filter(
            requester=user, status=ServiceRequest.Status.COMPLETED
        )
        .select_related("charge")
        .prefetch_related(entries)
        .order_by("-ended_at", "-created_at")[:MAX_HISTORY]
    )
    return [_row(s, s.payment_entries) for s in sessions]


def summary(rows):
    """Totals for the stat cards, worked out from the same rows the table shows."""
    now = timezone.localtime()
    paid = [r for r in rows if r["status"] == "successful"]
    this_month = [
        r
        for r in paid
        if (d := timezone.localtime(r["date"])).year == now.year
        and d.month == now.month
    ]
    # What this month's money went on, by kind of session, biggest first.
    by_category = {}
    for r in this_month:
        key = (r["category"], r["category_label"])
        by_category[key] = by_category.get(key, 0) + r["amount"]
    return {
        "total_spent": sum(r["amount"] for r in paid),
        "spent_this_month": sum(r["amount"] for r in this_month),
        "completed_sessions": len(rows),
        "by_category": [
            {"category": key, "label": label, "amount": amount}
            for (key, label), amount in sorted(
                by_category.items(), key=lambda item: (-item[1], item[0][0])
            )
        ],
    }
