from django.conf import settings
from django.db import models
from django.utils import timezone


class WalletEntry(models.Model):
    """One line in a person's wallet ledger. Entries are never edited or deleted, only settled.

    The amount is in whole Ugandan shillings: positive money in, negative money out. A person's
    balance is worked out from their entries (see services.balance), never stored.
    """

    class Kind(models.TextChoices):
        TOPUP = "topup", "Top-up"  # money paid in by mobile money
        PAYOUT = "payout", "Payout"  # money paid out to the person's mobile money
        SESSION_CHARGE = (
            "session_charge",
            "Session charge",
        )  # reserved for paying for calls
        SESSION_EARNING = (
            "session_earning",
            "Session earning",
        )  # reserved for paying interpreters
        ADJUSTMENT = "adjustment", "Adjustment"  # a correction made by an administrator

    class Status(models.TextChoices):
        PENDING = (
            "pending",
            "Pending",
        )  # waiting for the customer, or for an administrator
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"  # never happened; it does not count in the balance

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,  # a ledger must not vanish with the account
        related_name="wallet_entries",
    )
    kind = models.CharField(max_length=20, choices=Kind.choices)
    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.PENDING, db_index=True
    )
    amount = models.BigIntegerField(help_text="Whole UGX. Positive in, negative out.")
    currency = models.CharField(max_length=3, default="UGX")
    # Ours: sent to the provider as its transaction reference and used to match its replies.
    reference = models.CharField(max_length=64, unique=True)
    provider = models.CharField(max_length=20, blank=True)
    provider_ref = models.CharField(max_length=64, blank=True)
    phone_number = models.CharField(max_length=20, blank=True)
    network = models.CharField(max_length=10, blank=True)
    description = models.CharField(max_length=200, blank=True)
    # The session a charge (or a refund of it) is for. Empty for top-ups and payouts.
    service_request = models.ForeignKey(
        "service_requests.ServiceRequest",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="wallet_entries",
    )
    failure_reason = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    # A payout to a bank account: where it goes (copied from the person's bank details when they asked).
    bank_details = models.CharField(max_length=200, blank=True)
    # A payout: what the bank or mobile money charged to send it. The person bears it: they receive
    # amount - transfer_charge.
    transfer_charge = models.PositiveBigIntegerField(default=0)
    # No longer set: earnings are available as soon as the session ends (the 14-day wait was removed on
    # 2026-12-14, billing migration 0013). Kept so old rows and the wallet table stay unchanged.
    available_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name_plural = "wallet entries"
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(amount=0), name="wallet_entry_amount_not_zero"
            ),
        ]

    def __str__(self):
        return f"{self.user_id} {self.kind} {self.amount} ({self.status})"


class PaymentMethod(models.Model):
    """A mobile money number a Deaf user pays for sessions from. One of them is the selected one.

    The full number is kept so a payment prompt can be sent to it; the API only ever shows it masked.
    """

    class Network(models.TextChoices):
        MTN = "MTN", "MTN Mobile Money"
        AIRTEL = "AIRTEL", "Airtel Money"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="payment_methods",
    )
    network = models.CharField(max_length=10, choices=Network.choices)
    phone_number = models.CharField(
        max_length=20, help_text="Digits only, e.g. 256771234567."
    )
    is_selected = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-is_selected", "created_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "phone_number"], name="payment_method_unique_number"
            ),
            # At most one selected method per person.
            models.UniqueConstraint(
                fields=["user"],
                condition=models.Q(is_selected=True),
                name="payment_method_one_selected",
            ),
        ]

    def __str__(self):
        return f"{self.user_id} {self.network} ({'selected' if self.is_selected else 'saved'})"


class BankAccount(models.Model):
    """Where an interpreter wants payouts sent when they choose a bank instead of mobile money."""

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="bank_account")
    bank_name = models.CharField(max_length=80)
    account_name = models.CharField(max_length=120)
    account_number = models.CharField(max_length=40)
    branch = models.CharField(max_length=80, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def summary(self):
        branch = f", {self.branch}" if self.branch else ""
        return f"{self.bank_name}{branch}: {self.account_name}, {self.account_number}"[:200]

    def __str__(self):
        return f"{self.user_id}: {self.summary()}"
