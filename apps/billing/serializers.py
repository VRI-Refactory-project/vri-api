from rest_framework import serializers

from .models import BillingDetails, BillingPeriod, Invoice, InvoiceLine, Plan, Subscription


class PlanSerializer(serializers.ModelSerializer):
    class Meta:
        model = Plan
        fields = (
            "id",
            "name",
            "description",
            "minutes_per_month",
            "monthly_price",
            "annual_price",
            "is_active",
            "sort_order",
        )

    def validate(self, data):
        minutes = data.get("minutes_per_month", getattr(self.instance, "minutes_per_month", None))
        if minutes is not None and minutes < 1:
            raise serializers.ValidationError({"minutes_per_month": "Give at least 1 minute."})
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

    class Meta:
        model = Invoice
        fields = (
            "id",
            "number",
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
            "efris_fdn",
            "cancel_reason",
            "lines",
        )
        read_only_fields = fields


class ReferenceSerializer(serializers.Serializer):
    reference = serializers.CharField(max_length=100)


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
    emergency = serializers.BooleanField()


class UsageSerializer(serializers.Serializer):
    """This month's minutes against the allowance (the trial's during the trial)."""

    trial = serializers.BooleanField()
    window_start = serializers.DateTimeField()
    window_end = serializers.DateTimeField()
    days_left = serializers.IntegerField()
    allowance = serializers.IntegerField()
    used = serializers.IntegerField()
    remaining = serializers.IntegerField()
    percent = serializers.IntegerField()
    over = serializers.IntegerField()
    by_staff = UsageStaffSerializer(many=True)
    sessions = UsageSessionSerializer(many=True)
