import phonenumbers
from django.conf import settings
from rest_framework import serializers

NETWORKS = ("MTN", "AIRTEL")


def phone_digits(value):
    """A Ugandan or international number as digits only (2567…), or a ValidationError."""
    try:
        number = phonenumbers.parse(str(value), "UG")
    except phonenumbers.NumberParseException:
        raise serializers.ValidationError("Enter a valid phone number.") from None
    if not phonenumbers.is_valid_number(number):
        raise serializers.ValidationError("Enter a valid phone number.")
    return phonenumbers.format_number(
        number, phonenumbers.PhoneNumberFormat.E164
    ).lstrip("+")


class MoneyRequestSerializer(serializers.Serializer):
    """The amount, the mobile money network, and the number (the person's own if left out)."""

    amount = serializers.IntegerField(help_text="Whole UGX.")
    network = serializers.ChoiceField(choices=NETWORKS)
    phone_number = serializers.CharField(required=False)

    max_amount = None  # a subclass sets a ceiling

    def validate_amount(self, value):
        minimum = settings.WALLET_MIN_AMOUNT
        if value < minimum:
            raise serializers.ValidationError(
                f"The smallest amount is UGX {minimum:,}."
            )
        if self.max_amount and value > self.max_amount:
            raise serializers.ValidationError(
                f"The largest amount is UGX {self.max_amount:,}."
            )
        return value

    def validate_phone_number(self, value):
        return phone_digits(value)

    def validate(self, attrs):
        if "phone_number" not in attrs:
            attrs["phone_number"] = phone_digits(
                self.context["request"].user.phone_number
            )
        return attrs


class TopUpRequestSerializer(MoneyRequestSerializer):
    @property
    def max_amount(self):
        return settings.WALLET_MAX_TOPUP


class PayoutRequestSerializer(MoneyRequestSerializer):
    """To mobile money (network and number, as before), or to the person's saved bank account."""

    method = serializers.ChoiceField(
        choices=("mobile_money", "bank"), default="mobile_money"
    )
    network = serializers.ChoiceField(choices=NETWORKS, required=False)

    def validate(self, attrs):
        if attrs["method"] == "bank":
            account = getattr(self.context["request"].user, "bank_account", None)
            if account is None:
                raise serializers.ValidationError(
                    {"method": ["Add your bank details first."]}
                )
            attrs["bank_details"] = account.summary()
            attrs["phone_number"], attrs["network"] = "", ""
            return attrs
        if not attrs.get("network"):
            raise serializers.ValidationError(
                {"network": ["Choose the mobile money network."]}
            )
        return super().validate(attrs)


class BankAccountSerializer(serializers.Serializer):
    bank_name = serializers.CharField(max_length=80)
    account_name = serializers.CharField(max_length=120)
    account_number = serializers.RegexField(
        r"^[0-9 -]{5,40}$",
        max_length=40,
        error_messages={"invalid": "Use the account number's digits only."},
    )
    branch = serializers.CharField(
        max_length=80, required=False, allow_blank=True, default=""
    )

    def validate(self, attrs):
        return {
            key: value.strip() if isinstance(value, str) else value
            for key, value in attrs.items()
        }


class EntrySerializer(serializers.Serializer):
    id = serializers.IntegerField()
    reference = serializers.CharField()
    kind = serializers.CharField()
    status = serializers.CharField()
    amount = serializers.IntegerField(help_text="Whole UGX; negative means money out.")
    currency = serializers.CharField()
    description = serializers.CharField()
    failure_reason = serializers.CharField()
    network = serializers.CharField()
    phone_ending = serializers.CharField(help_text="Last four digits only.")
    created_at = serializers.DateTimeField()
    completed_at = serializers.DateTimeField(allow_null=True)
    available_at = serializers.DateTimeField(
        allow_null=True,
        help_text="A session earning can be withdrawn from then; empty: at once.",
    )
    bank_details = serializers.CharField(
        help_text="A payout to a bank account: where it goes."
    )
    transfer_charge = serializers.IntegerField(
        help_text="A payout: what sending it cost (taken from it)."
    )
    redirect_url = serializers.CharField(
        help_text="A new top-up: the payment page to open, if any."
    )


def entry_data(entry):
    return {
        "id": entry.id,
        "reference": entry.reference,
        "kind": entry.kind,
        "status": entry.status,
        "amount": entry.amount,
        "currency": entry.currency,
        "description": entry.description,
        "failure_reason": entry.failure_reason,
        "network": entry.network,
        "phone_ending": entry.phone_number[-4:],
        "created_at": entry.created_at,
        "completed_at": entry.completed_at,
        "available_at": entry.available_at,
        "bank_details": entry.bank_details,
        "transfer_charge": entry.transfer_charge,
        "redirect_url": getattr(entry, "redirect_url", ""),
    }


class WalletSerializer(serializers.Serializer):
    currency = serializers.CharField()
    payments_available = serializers.BooleanField(
        help_text="False while no payment provider keys are set."
    )
    available = serializers.IntegerField()
    pending = serializers.IntegerField(
        help_text="On its way: waiting top-ups, and earnings that cannot be withdrawn yet."
    )
    earning_wait_days = serializers.IntegerField(
        help_text="Days after a call before an interpreter can withdraw its earning."
    )
    earned = serializers.IntegerField(
        help_text="Everything that has come in and settled, whether or not it was paid out since."
    )
    transactions = EntrySerializer(many=True)
    rate_per_minute = serializers.IntegerField(
        help_text="UGX a minute for a Deaf user's call."
    )
    minimum_to_start = serializers.IntegerField(
        help_text="Balance a Deaf user needs to start a call (15 minutes at the rate)."
    )
    minutes_available = serializers.IntegerField(
        help_text="How many minutes of call the available balance pays for."
    )
    trial_calls_left = serializers.IntegerField(
        help_text="Free trial calls not used yet."
    )
    free_minutes = serializers.IntegerField(
        help_text="Free minutes at the start of each trial call."
    )


class PaymentMethodSerializer(serializers.Serializer):
    """A saved mobile money number. The number is only ever shown masked."""

    id = serializers.IntegerField(read_only=True)
    network = serializers.ChoiceField(choices=NETWORKS)
    phone_number = serializers.CharField(
        write_only=True, help_text="The full number. It is never sent back."
    )
    phone_masked = serializers.SerializerMethodField(
        help_text="For example +256 77• ••• 482."
    )
    is_selected = serializers.BooleanField(
        required=False,
        help_text="Only `true` is accepted: select another number to unselect this one.",
    )

    def get_phone_masked(self, obj) -> str:
        from .payments import mask_number

        return mask_number(obj.phone_number)

    def validate_phone_number(self, value):
        return phone_digits(value)

    def validate_is_selected(self, value):
        if not value:
            raise serializers.ValidationError(
                "Select another number instead; one number is always selected."
            )
        return value


class PaymentRowSerializer(serializers.Serializer):
    id = serializers.IntegerField(help_text="The session's id.")
    description = serializers.CharField()
    date = serializers.DateTimeField()
    duration_minutes = serializers.IntegerField(allow_null=True)
    category = serializers.CharField(help_text="The kind of session, e.g. MEDICAL.")
    category_label = serializers.CharField(
        help_text="The same, for people to read, e.g. Medical."
    )
    provider = serializers.CharField(
        help_text="MTN or AIRTEL; empty when nothing was charged."
    )
    amount = serializers.IntegerField(
        allow_null=True,
        help_text="Whole UGX; null while the session has not been billed.",
    )
    status = serializers.ChoiceField(
        choices=["successful", "failed", "refunded", "free", "pending", "unbilled"]
    )
    free_minutes = serializers.IntegerField(
        help_text="Free trial minutes at the start of the call."
    )


class PaymentSummarySerializer(serializers.Serializer):
    total_spent = serializers.IntegerField()
    spent_this_month = serializers.IntegerField()
    completed_sessions = serializers.IntegerField()
    by_category = serializers.ListField(
        child=serializers.DictField(),
        help_text="This month's spending by kind of session: category, label, amount.",
    )


class PaymentsSerializer(serializers.Serializer):
    currency = serializers.CharField()
    free_minutes = serializers.IntegerField(
        help_text="How many minutes of each free trial call are free."
    )
    trial_calls_left = serializers.IntegerField()
    rate_per_minute = serializers.IntegerField(
        help_text="What each paid minute costs (the Starter price)."
    )
    summary = PaymentSummarySerializer()
    history = PaymentRowSerializer(many=True)
