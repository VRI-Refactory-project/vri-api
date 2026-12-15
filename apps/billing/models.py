"""Institution billing: price plans, subscriptions and invoices (institution billing, batch 1).

Institutions pay by invoice and bank transfer: SignConnect issues its own numbered invoices, an
administrator marks them paid once the money is in the bank. Amounts are whole Ugandan shillings.
SignConnect is not VAT registered, so no VAT is charged (invoices from before keep theirs). An institution
may withhold tax (BILLING_WHT_PERCENT) and send a WHT certificate; the invoice is still paid in full.

Billing never refuses an emergency session: see services.py.
"""

from django.conf import settings
from django.db import models
from django.utils import timezone
from django.db.models import Q


class BillingPeriod(models.TextChoices):
    MONTHLY = "monthly", "Monthly"
    ANNUAL = "annual", "Annual"


class Plan(models.Model):
    """A subscription plan an institution can choose. Set up by SignConnect administrators.

    Pricing v2 (the client's package pricing): a monthly fee (0 for pay as you go), minutes included
    each month, and a price per minute for every minute beyond them. Calls over two hours count double
    (two interpreters). One plan is the default: every approved institution starts on it.

    Changing or retiring a plan never changes what an institution already signed up for: a
    subscription keeps a copy of the price, minutes and rate it started with.
    """

    name = models.CharField(max_length=60, unique=True)
    description = models.CharField(max_length=200, blank=True, default="")
    minutes_per_month = models.PositiveIntegerField(help_text="Minutes included each month (0: pay as you go).")
    monthly_price = models.PositiveBigIntegerField(help_text="Whole UGX per month, VAT-exclusive (0: no fee).")
    # Yearly billing was dropped in pricing v2; kept so old records still read.
    annual_price = models.PositiveBigIntegerField(default=0, help_text="Not used (monthly billing only).")
    rate_per_minute = models.PositiveIntegerField(
        default=0, help_text="Whole UGX per minute beyond the included minutes, VAT-exclusive."
    )
    features = models.JSONField(default=list, blank=True, help_text="Short lines shown on the plan card.")
    is_default = models.BooleanField(
        default=False, help_text="Every approved institution starts on this plan (only one)."
    )
    is_active = models.BooleanField(default=True, help_text="Retired plans cannot be chosen any more.")
    sort_order = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["sort_order", "monthly_price", "id"]

    def __str__(self):
        return self.name

    def price_for(self, period):
        return self.annual_price if period == BillingPeriod.ANNUAL else self.monthly_price


class Subscription(models.Model):
    """An institution's plan. At most one is open (not cancelled) per institution.

    The first one an institution ever has starts with a free trial. Cancelling during the trial ends it
    at once and nothing is owed; cancelling later stops the renewal and the service runs to the end of
    the period already invoiced. A plan change during the trial applies at once, later from the next
    period (next_plan).
    """

    class Status(models.TextChoices):
        TRIAL = "trial", "Free trial"
        ACTIVE = "active", "Active"
        PAST_DUE = "past_due", "Payment overdue"
        CANCELLED = "cancelled", "Cancelled"

    institution = models.ForeignKey(
        "institutions.InstitutionProfile", on_delete=models.PROTECT, related_name="subscriptions"
    )
    plan = models.ForeignKey(Plan, on_delete=models.PROTECT, related_name="subscriptions")
    billing_period = models.CharField(max_length=10, choices=BillingPeriod.choices)
    status = models.CharField(max_length=12, choices=Status.choices, db_index=True)
    # A copy of what was agreed, so later price changes do not alter it.
    minutes_per_month = models.PositiveIntegerField()
    price = models.PositiveBigIntegerField(help_text="Whole UGX per billing period, VAT-exclusive.")
    rate_per_minute = models.PositiveIntegerField(default=0, help_text="Whole UGX per minute beyond the included.")
    trial_ends_at = models.DateTimeField(null=True, blank=True)
    current_period_start = models.DateTimeField()
    current_period_end = models.DateTimeField()
    # A change asked for after the trial, applied when the next period starts.
    next_plan = models.ForeignKey(
        Plan, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    next_billing_period = models.CharField(max_length=10, choices=BillingPeriod.choices, blank=True, default="")
    cancel_at_period_end = models.BooleanField(default=False)
    # Batch 3: the end of the last monthly usage window that was closed (overage worked out and
    # invoiced). Empty until the first window after the trial closes.
    usage_closed_until = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    started_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["institution"],
                condition=~Q(status="cancelled"),
                name="one_open_subscription_per_institution",
            ),
        ]

    def __str__(self):
        return f"{self.institution} on {self.plan} ({self.get_status_display()})"


class BillingDetails(models.Model):
    """Who an institution's invoices are addressed to. Kept by the institution administrator."""

    institution = models.OneToOneField(
        "institutions.InstitutionProfile", on_delete=models.CASCADE, related_name="billing_details"
    )
    billing_email = models.EmailField(blank=True, default="", help_text="Empty: the administrator's email.")
    address = models.TextField(blank=True, default="")
    tin = models.CharField(max_length=20, blank=True, default="", help_text="The institution's own TIN, if any.")
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Billing details of {self.institution}"


class InvoiceCounter(models.Model):
    """The last invoice number used in a year, so numbers run SC-INV-2026-0001, -0002, ... without gaps."""

    year = models.PositiveSmallIntegerField(primary_key=True)
    last = models.PositiveIntegerField(default=0)


class MoneyAccount(models.TextChoices):
    """SignConnect's accounts that hold money (the pool): what is paid in and out goes through one of them."""

    BANK = "bank", "Bank account"
    AIRTEL = "airtel_merchant", "Airtel merchant"


class Invoice(models.Model):
    """A SignConnect invoice. Never deleted: a mistaken one is cancelled, with a reason.

    Who it is billed to is copied in when it is issued, so it reads the same later.
    """

    class Status(models.TextChoices):
        ISSUED = "issued", "Issued"
        PAID = "paid", "Paid"
        OVERDUE = "overdue", "Overdue"
        CANCELLED = "cancelled", "Cancelled"

    class Kind(models.TextChoices):
        PLAN = "plan", "Plan"
        TOPUP = "topup", "Extra minutes"  # batch 3 packs, no longer sold
        OVERAGE = "overage", "Minutes used"
        ONE_OFF = "one_off", "One-off booking"

    number = models.CharField(max_length=24, unique=True)
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.PLAN)
    institution = models.ForeignKey(
        "institutions.InstitutionProfile", on_delete=models.PROTECT, related_name="invoices"
    )
    subscription = models.ForeignKey(
        Subscription, on_delete=models.SET_NULL, null=True, blank=True, related_name="invoices"
    )
    period_start = models.DateTimeField(null=True, blank=True)
    period_end = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.ISSUED, db_index=True)
    issued_at = models.DateTimeField()
    due_date = models.DateField()
    subtotal = models.PositiveBigIntegerField()
    # No VAT is charged (SignConnect is not VAT registered): 0 on new invoices, kept for older ones.
    vat_percent = models.PositiveSmallIntegerField(default=0)
    vat_amount = models.PositiveBigIntegerField(default=0)
    total = models.PositiveBigIntegerField()
    bill_to_name = models.CharField(max_length=200)
    bill_to_email = models.EmailField(blank=True, default="")
    bill_to_address = models.TextField(blank=True, default="")
    bill_to_tin = models.CharField(max_length=20, blank=True, default="")
    paid_at = models.DateTimeField(null=True, blank=True)
    paid_reference = models.CharField(max_length=100, blank=True, default="", help_text="The bank reference.")
    # Which of SignConnect's accounts the payment arrived in.
    paid_to = models.CharField(max_length=20, choices=MoneyAccount.choices, blank=True, default="")
    # How it was paid: by bank transfer, plus any withholding tax the institution paid to URA for us.
    amount_received = models.PositiveBigIntegerField(default=0, help_text="Received by bank transfer.")
    wht_amount = models.PositiveBigIntegerField(default=0, help_text="Withholding tax deducted by the institution.")
    wht_certificate = models.CharField(
        max_length=60, blank=True, default="", help_text="The WHT certificate number (can be added later)."
    )
    marked_paid_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    # The Fiscal Document Number of the matching EFRIS invoice issued on URA's portal.
    efris_fdn = models.CharField(max_length=40, blank=True, default="")
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancel_reason = models.CharField(max_length=200, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-issued_at", "-id"]

    def __str__(self):
        return f"{self.number} ({self.get_status_display()})"


class InvoiceLine(models.Model):
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="lines")
    description = models.CharField(max_length=300)
    quantity = models.PositiveIntegerField(default=1)
    unit_price = models.PositiveBigIntegerField()
    amount = models.PositiveBigIntegerField()

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return self.description


class SessionCharge(models.Model):
    """What one finished session counted for (batch 2: usage and the one charging rule, charging.py).

    Written once when the session ends and never changed, so a later change of rates or plans does not
    alter past sessions. Whoever started the call pays: staff (or an administrator) of an institution
    use the institution's plan minutes; a Deaf user pays for their own sessions (deaf_pricing.price, collected
    from their mobile money number).
    """

    class Payer(models.TextChoices):
        INSTITUTION = "institution", "Institution"
        DEAF_USER = "deaf_user", "Deaf user"

    service_request = models.OneToOneField(
        "service_requests.ServiceRequest", on_delete=models.PROTECT, related_name="charge"
    )
    payer = models.CharField(max_length=12, choices=Payer.choices)
    institution = models.ForeignKey(
        "institutions.InstitutionProfile",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="session_charges",
    )
    # When the session ended: which usage window (month) its minutes count in.
    ended_at = models.DateTimeField(db_index=True)
    minutes = models.PositiveIntegerField(help_text="How long the session lasted.")
    emergency = models.BooleanField(default=False)
    # Pricing v2. One of the institution's free trial calls: its first free_minutes cost nothing.
    trial = models.BooleanField(default=False)
    free_minutes = models.PositiveIntegerField(default=0)
    # Calls over two hours need two interpreters: every minute counts `multiplier` times.
    multiplier = models.PositiveSmallIntegerField(default=1)
    # What counts against the plan: (minutes - free_minutes) x multiplier.
    units = models.PositiveIntegerField(default=0)
    # The plan's price per minute when the session ended (for the interpreter's share).
    plan_rate = models.PositiveIntegerField(default=0)
    # How many people joined the call (LiveKit counts participant-minutes; kept for cost tracking).
    participants = models.PositiveSmallIntegerField(default=0)
    interpreter = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    interpreter_rate = models.PositiveIntegerField(help_text="Whole UGX per minute when the session ended.")
    interpreter_earning = models.PositiveBigIntegerField(default=0)
    # The earning paid into the interpreter's wallet; empty when none was paid (e.g. backfilled usage).
    earning_entry = models.OneToOneField(
        "wallet.WalletEntry", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    # An institution's free trial call: the earning for its free minutes, paid by SignConnect and available
    # at once (earning_entry then holds the rest, which waits for the institution's invoice to be paid).
    free_earning_entry = models.OneToOneField(
        "wallet.WalletEntry", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    # --- a Deaf user's own session (deaf_pricing.price, written once with the session) ---
    # first_session, eligible_for_subsidy, subsidised_minutes and subsidy_cost are from the old price list,
    # kept so sessions charged before the Starter rate still read.
    # free_minutes (above) is shared: an institution's free trial minutes, or a Deaf user's free minutes.
    deaf_user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    first_session = models.BooleanField(default=False)
    eligible_for_subsidy = models.BooleanField(default=False)
    subsidised_minutes = models.PositiveIntegerField(default=0)
    paid_minutes = models.PositiveIntegerField(default=0)
    session_value = models.PositiveBigIntegerField(default=0, help_text="Full price, whole UGX.")
    subsidy_cost = models.PositiveBigIntegerField(default=0)
    platform_fee = models.PositiveBigIntegerField(default=0)
    free_cost = models.PositiveBigIntegerField(default=0, help_text="The platform's cost of the free minutes.")
    amount_due = models.PositiveBigIntegerField(default=0, help_text="What the Deaf user pays, whole UGX.")

    class PaymentStatus(models.TextChoices):
        NOT_REQUIRED = "not_required", "Nothing to pay"
        PENDING = "pending", "Waiting to be collected"
        PAID = "paid", "Paid"
        FAILED = "failed", "Payment failed"

    payment_status = models.CharField(
        max_length=12, choices=PaymentStatus.choices, default=PaymentStatus.NOT_REQUIRED, db_index=True
    )
    payment_reference = models.CharField(max_length=64, blank=True)
    payment_provider_ref = models.CharField(max_length=64, blank=True)
    payment_network = models.CharField(max_length=12, blank=True)  # the mobile money network last tried
    payment_message = models.CharField(max_length=200, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-ended_at", "-id"]
        indexes = [models.Index(fields=["institution", "ended_at"])]

    def __str__(self):
        return f"Session {self.service_request_id}: {self.minutes} min ({self.get_payer_display()})"


class TopUp(models.Model):
    """Extra minutes an institution administrator bought (batch 3). Added at once, invoiced at once, and
    usable until the end of the billing period they were bought in."""

    subscription = models.ForeignKey(Subscription, on_delete=models.PROTECT, related_name="topups")
    institution = models.ForeignKey(
        "institutions.InstitutionProfile", on_delete=models.PROTECT, related_name="topups"
    )
    minutes = models.PositiveIntegerField()
    price = models.PositiveBigIntegerField(help_text="Whole UGX, VAT-exclusive.")
    valid_until = models.DateTimeField()
    invoice = models.OneToOneField(Invoice, on_delete=models.PROTECT, related_name="topup")
    bought_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    created_at = models.DateTimeField(db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"+{self.minutes} min for {self.institution}"


class UsageWindowClose(models.Model):
    """One closed month of a subscription (batch 3): what was used, how much came from top-ups, and the
    minutes over the plan (invoiced at the rate of the day). Written once by the sweep."""

    subscription = models.ForeignKey(Subscription, on_delete=models.PROTECT, related_name="closed_windows")
    window_start = models.DateTimeField()
    window_end = models.DateTimeField()
    plan_minutes = models.PositiveIntegerField()
    used = models.PositiveIntegerField()
    topup_used = models.PositiveIntegerField(default=0)
    overage = models.PositiveIntegerField(default=0)
    invoice = models.OneToOneField(
        Invoice, on_delete=models.PROTECT, null=True, blank=True, related_name="usage_window"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-window_start"]
        constraints = [
            models.UniqueConstraint(fields=["subscription", "window_start"], name="one_close_per_usage_window"),
        ]

    def __str__(self):
        return f"{self.subscription} {self.window_start:%Y-%m-%d}: {self.used} used, {self.overage} over"


class BillingAlert(models.Model):
    """That an institution was already told something once (80% or 100% of a month's minutes, an
    invoice so overdue that only emergencies work), so it is never sent twice."""

    class Kind(models.TextChoices):
        USAGE_80 = "usage_80", "80% of minutes used"  # batch 3, replaced by LOW_MINUTES
        USAGE_100 = "usage_100", "All minutes used"  # batch 3, no longer sent
        OVERDUE_LIMIT = "overdue_limit", "Only emergencies until an overdue invoice is paid"
        LOW_MINUTES = "low_minutes", "Few included minutes left this month"
        RENEWAL_REMINDER = "renewal_reminder", "The plan renews in a week"
        EMERGENCY_WHILE_BLOCKED = "emergency_blocked", "Emergency call while calls are paused"

    institution = models.ForeignKey(
        "institutions.InstitutionProfile", on_delete=models.CASCADE, related_name="billing_alerts"
    )
    kind = models.CharField(max_length=20, choices=Kind.choices)
    # Which month (its start) or which invoice (its number) the alert was about.
    key = models.CharField(max_length=40)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["institution", "kind", "key"], name="one_billing_alert_per_key"),
        ]


class MoneyMovement(models.Model):
    """Money into or out of one of SignConnect's accounts (the pool). Written when the money moves: an invoice
    paid, a Deaf user's top-up, a payout sent, a transfer between the accounts, or the balance an administrator
    entered from the statement to start from. Never edited; the balance of an account is the sum."""

    class Kind(models.TextChoices):
        OPENING_BALANCE = "opening_balance", "Opening balance"
        INVOICE_PAYMENT = "invoice_payment", "Invoice paid"
        TOPUP = "topup", "Deaf user's top-up"
        PAYOUT = "payout", "Payout sent"
        TRANSFER_OUT = "transfer_out", "Moved to the other account"
        TRANSFER_IN = "transfer_in", "Moved from the other account"
        TRANSFER_CHARGE = "transfer_charge", "Charge for moving money"

    account = models.CharField(max_length=20, choices=MoneyAccount.choices)
    kind = models.CharField(max_length=20, choices=Kind.choices)
    amount = models.BigIntegerField(help_text="Whole UGX: positive in, negative out.")
    occurred_on = models.DateField(help_text="The day it shows on the statement.")
    reference = models.CharField(max_length=100, blank=True, default="")
    description = models.CharField(max_length=200, blank=True, default="")
    invoice = models.OneToOneField(
        Invoice, on_delete=models.PROTECT, null=True, blank=True, related_name="money_movement"
    )
    wallet_entry = models.OneToOneField(
        "wallet.WalletEntry", on_delete=models.PROTECT, null=True, blank=True, related_name="money_movement"
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-occurred_on", "-id"]
        indexes = [models.Index(fields=["account", "occurred_on"])]
        constraints = [
            models.CheckConstraint(condition=~models.Q(amount=0), name="money_movement_amount_not_zero"),
        ]

    def __str__(self):
        return f"{self.get_account_display()} {self.amount:+,} ({self.get_kind_display()})"


class MinuteCredit(models.Model):
    """Minutes a SignConnect administrator gave an institution back (a failed call, a correction). They come
    off the minutes charged when the month closes, and the invoice lists them."""

    institution = models.ForeignKey(
        "institutions.InstitutionProfile", on_delete=models.PROTECT, related_name="minute_credits"
    )
    minutes = models.PositiveIntegerField()
    reason = models.CharField(max_length=200)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(default=timezone.now)
    # The month it came off, once that month is closed. Empty: the current month.
    usage_window = models.ForeignKey(
        UsageWindowClose, on_delete=models.PROTECT, null=True, blank=True, related_name="credits"
    )

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"{self.minutes} min for {self.institution}: {self.reason}"


class OneOffBooking(models.Model):
    """Card G: an organisation without an account books an interpreter from the landing page.

    The organisation never gets a sign-in. A SignConnect administrator reviews the request; accepting it books the
    session (offered to interpreters at once) and emails the invoice PDF and the booking's own link
    (/booking/<access_code>), where they follow the booking and join the call. The call opens only once the invoice
    is paid. Behind the scenes the organisation is a hidden institution record that nobody can sign in to, because
    invoices and sessions belong to one. Its minutes are prepaid, so they are never charged again.
    """

    class Status(models.TextChoices):
        REQUESTED = "requested", "Waiting for review"
        ACCEPTED = "accepted", "Booked, waiting for payment"
        CONFIRMED = "confirmed", "Booked and paid"
        DECLINED = "declined", "Declined"

    organisation_name = models.CharField(max_length=200)
    tin = models.CharField(max_length=20, blank=True, default="")
    contact_name = models.CharField(max_length=150)
    email = models.EmailField()
    phone = models.CharField(max_length=20, help_text="Digits with the country code, e.g. 256772123456.")
    date = models.DateField()
    time = models.TimeField()
    duration = models.PositiveIntegerField(help_text="Minutes booked.")
    session_type = models.CharField(max_length=20)
    note = models.CharField(max_length=500, blank=True, default="")
    rate = models.PositiveIntegerField(help_text="Whole UGX per minute when it was requested (the Starter rate).")
    price = models.PositiveBigIntegerField(help_text="Whole UGX: duration x rate.")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.REQUESTED, db_index=True)
    decline_reason = models.CharField(max_length=300, blank=True, default="")
    institution = models.ForeignKey(
        "institutions.InstitutionProfile", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    invoice = models.OneToOneField(
        Invoice, on_delete=models.PROTECT, null=True, blank=True, related_name="one_off_booking"
    )
    # The secret in the organisation's link to the booking (no sign-in): set when it is accepted.
    access_code = models.CharField(max_length=64, unique=True, null=True, blank=True, editable=False)
    # The booked session's blocks (at most 2 hours each), made when it is accepted.
    sessions = models.ManyToManyField("interpreters.ScheduledSession", blank=True, related_name="one_off_bookings")
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"{self.organisation_name}, {self.date} {self.time:%H:%M} ({self.get_status_display()})"
