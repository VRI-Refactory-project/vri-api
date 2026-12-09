from rest_framework import serializers

from .models import BillingDetails, BillingPeriod, Invoice, InvoiceLine, MoneyAccount, Plan, Subscription


class PlanSerializer(serializers.ModelSerializer):
    class Meta:
        model = Plan
        fields = (
            "id",
            "name",
            "description",
            "minutes_per_month",
            "monthly_price",
            "rate_per_minute",
            "features",
            "is_default",
            "is_active",
            "sort_order",
        )
        read_only_fields = ("is_default",)

    def validate_features(self, value):
        if not isinstance(value, list) or not all(isinstance(line, str) for line in value):
            raise serializers.ValidationError("Give a list of short lines.")
        return [line.strip()[:80] for line in value if line.strip()][:6]

    def validate(self, data):
        rate = data.get("rate_per_minute", getattr(self.instance, "rate_per_minute", None))
        if not rate or rate < 1:
            raise serializers.ValidationError({"rate_per_minute": "Give a price per minute."})
        return data


class SubscriptionSerializer(serializers.ModelSerializer):
    plan = PlanSerializer(read_only=True)
    next_plan = PlanSerializer(read_only=True)
    status_label = serializers.CharField(source="get_status_display", read_only=True)

    class Meta:
        model = Subscription
        fields = (
            "id",
            "plan",
            "billing_period",
            "status",
            "status_label",
            "minutes_per_month",
            "price",
            "rate_per_minute",
            "trial_ends_at",
            "current_period_start",
            "current_period_end",
            "next_plan",
            "next_billing_period",
            "cancel_at_period_end",
            "cancelled_at",
        )
        read_only_fields = fields


class SubscribeSerializer(serializers.Serializer):
    plan = serializers.PrimaryKeyRelatedField(queryset=Plan.objects.all())
    billing_period = serializers.ChoiceField(choices=BillingPeriod.choices)


class BillingDetailsSerializer(serializers.ModelSerializer):
    class Meta:
        model = BillingDetails
        fields = ("billing_email", "address", "tin")


class InvoiceLineSerializer(serializers.ModelSerializer):
    class Meta:
        model = InvoiceLine
        fields = ("description", "quantity", "unit_price", "amount")


class InvoiceSerializer(serializers.ModelSerializer):
    lines = InvoiceLineSerializer(many=True, read_only=True)
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    institution = serializers.CharField(source="institution.organisation_name", read_only=True)
    kind_label = serializers.CharField(source="get_kind_display", read_only=True)
    wht_certificate_due = serializers.SerializerMethodField()

    def get_wht_certificate_due(self, obj) -> bool:
        """Paid with withholding tax, but the certificate has not been recorded yet."""
        return obj.status == Invoice.Status.PAID and obj.wht_amount > 0 and not obj.wht_certificate

    class Meta:
        model = Invoice
        fields = (
            "id",
            "number",
            "kind",
            "kind_label",
            "institution",
            "status",
            "status_label",
            "issued_at",
            "due_date",
            "period_start",
            "period_end",
            "subtotal",
            "vat_percent",
            "vat_amount",
            "total",
            "bill_to_name",
            "paid_at",
            "paid_reference",
            "paid_to",
            "amount_received",
            "wht_amount",
            "wht_certificate",
            "wht_certificate_due",
            "efris_fdn",
            "cancel_reason",
            "lines",
        )
        read_only_fields = fields


class ReferenceSerializer(serializers.Serializer):
    """Mark paid: the bank reference, and how much came by bank and as withholding tax (optional: by
    default the whole total by bank). The WHT certificate number can be given now or later."""

    reference = serializers.CharField(max_length=100)
    paid_to = serializers.ChoiceField(
        choices=MoneyAccount.choices, default=MoneyAccount.BANK, help_text="Which account the money arrived in."
    )
    amount_received = serializers.IntegerField(min_value=0, required=False)
    wht_amount = serializers.IntegerField(min_value=0, required=False, default=0)
    wht_certificate = serializers.CharField(max_length=60, required=False, allow_blank=True, default="")
    paid_on = serializers.DateField(required=False)


class WhtCertificateSerializer(serializers.Serializer):
    certificate = serializers.CharField(max_length=60)


class FdnSerializer(serializers.Serializer):
    fdn = serializers.CharField(max_length=40)


class ReasonSerializer(serializers.Serializer):
    reason = serializers.CharField(max_length=200)


class UsageStaffSerializer(serializers.Serializer):
    staff_id = serializers.IntegerField(allow_null=True)
    name = serializers.CharField()
    department = serializers.CharField()
    minutes = serializers.IntegerField()
    sessions = serializers.IntegerField()


class UsageSessionSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    ended_at = serializers.DateTimeField()
    staff = serializers.CharField()
    minutes = serializers.IntegerField()
    counted = serializers.IntegerField()
    emergency = serializers.BooleanField()
    long_call = serializers.BooleanField()
    trial = serializers.BooleanField()


class UsageTrialSerializer(serializers.Serializer):
    calls_total = serializers.IntegerField()
    calls_used = serializers.IntegerField()
    calls_left = serializers.IntegerField()
    minutes_per_call = serializers.IntegerField()


class UsageLimitSerializer(serializers.Serializer):
    code = serializers.CharField()
    message = serializers.CharField()


class UsageSerializer(serializers.Serializer):
    """This month's minutes counted against the plan, what is left or charged extra, and the trial calls."""

    plan = serializers.CharField()
    fee = serializers.IntegerField()
    rate = serializers.IntegerField()
    window_start = serializers.DateTimeField()
    window_end = serializers.DateTimeField()
    days_left = serializers.IntegerField()
    included = serializers.IntegerField()
    used = serializers.IntegerField()
    remaining = serializers.IntegerField()
    credited = serializers.IntegerField(help_text="Minutes SignConnect gave back this month.")
    percent = serializers.IntegerField()
    extra = serializers.IntegerField()
    extra_charge = serializers.IntegerField()
    low = serializers.BooleanField()
    long_calls = serializers.IntegerField()
    trial = UsageTrialSerializer()
    limited = UsageLimitSerializer(allow_null=True)
    emergency_calls_left = serializers.IntegerField(allow_null=True)
    by_staff = UsageStaffSerializer(many=True)
    sessions = UsageSessionSerializer(many=True)


class DeafRateSerializer(serializers.Serializer):
    """What a Deaf user's own sessions cost: the Starter price per minute after their free trial calls."""

    rate_per_minute = serializers.IntegerField()
    trial_calls_left = serializers.IntegerField()
    trial_call_minutes = serializers.IntegerField()
