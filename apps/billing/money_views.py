"""SignConnect administrators: the accounts that hold the money (the pool), their opening balances, and money
moved between them (money.py)."""

from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import IsAdminRole

from . import money, overview, services
from .models import MoneyAccount, MoneyMovement

TAGS = ["Billing admin"]
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
RECENT = 100


class MovementSerializer(serializers.ModelSerializer):
    account_label = serializers.CharField(source="get_account_display")
    kind_label = serializers.CharField(source="get_kind_display")
    invoice_number = serializers.CharField(source="invoice.number", default="")
    created_by_name = serializers.CharField(source="created_by.full_name", default="")

    class Meta:
        model = MoneyMovement
        fields = (
            "id",
            "account",
            "account_label",
            "kind",
            "kind_label",
            "amount",
            "occurred_on",
            "reference",
            "description",
            "invoice_number",
            "created_by_name",
            "created_at",
        )


class OpeningBalanceSerializer(serializers.Serializer):
    account = serializers.ChoiceField(choices=MoneyAccount.choices)
    amount = serializers.IntegerField(min_value=0)
    date = serializers.DateField()


class TransferSerializer(serializers.Serializer):
    from_account = serializers.ChoiceField(choices=MoneyAccount.choices)
    to_account = serializers.ChoiceField(choices=MoneyAccount.choices)
    amount = serializers.IntegerField(min_value=1)
    charge = serializers.IntegerField(min_value=0, required=False, default=0)
    date = serializers.DateField(required=False)
    reference = serializers.CharField(max_length=100, required=False, allow_blank=True, default="")


def accounts_data():
    balances = money.balances()
    opening = money.opening_balances()
    return [
        {
            "account": account,
            "label": label,
            "balance": balances[account],
            "opening_balance": (
                {"amount": opening[account].amount if account in opening else 0,
                 "date": opening[account].occurred_on}
                if account in opening
                else None
            ),
        }
        for account, label in MoneyAccount.choices
    ]


class AdminMoneyView(APIView):
    """What each account holds, and the latest money in and out."""

    permission_classes = [IsAdminRole]

    @extend_schema(tags=TAGS, summary="SignConnect's accounts and recent money in and out",
                   responses={200: OpenApiTypes.OBJECT})
    def get(self, request):
        movements = MoneyMovement.objects.select_related("invoice", "created_by")[:RECENT]
        return Response({"accounts": accounts_data(), "movements": MovementSerializer(movements, many=True).data})


class AdminPoolView(APIView):
    """The Pool tab: what the accounts hold and whose money it is."""

    permission_classes = [IsAdminRole]

    @extend_schema(tags=TAGS, summary="The pool: what SignConnect's accounts hold and whose money it is",
                   parameters=[OpenApiParameter("month", str, description="YYYY-MM (default: this month)")],
                   responses={200: OpenApiTypes.OBJECT})
    def get(self, request):
        return Response(money.pool(month=_month(request)))


def _month(request):
    """?month=YYYY-MM, or None for this month."""
    from datetime import date

    value = request.query_params.get("month", "")
    if not value:
        return None
    try:
        year, month = (int(part) for part in value.split("-"))
        return date(year, month, 1)
    except ValueError:
        raise ValidationError({"month": ["Use YYYY-MM, e.g. 2026-12."]}) from None


class AdminMoneyExportView(APIView):
    """Export for accountant: the month's money in and out as an Excel statement."""

    permission_classes = [IsAdminRole]

    @extend_schema(tags=TAGS, summary="The month's money in and out (an Excel statement)",
                   parameters=[OpenApiParameter("month", str, description="YYYY-MM (default: this month)")],
                   responses={(200, XLSX): OpenApiTypes.BINARY})
    def get(self, request):
        month = _month(request) or timezone.localdate()
        response = HttpResponse(money.export_xlsx(month), content_type=XLSX)
        response["Content-Disposition"] = f'attachment; filename="SignConnect-money-{month:%Y-%m}.xlsx"'
        return response


class AdminOpeningBalanceView(APIView):
    permission_classes = [IsAdminRole]

    @extend_schema(tags=TAGS, summary="Set an account's balance from its statement (once; again to correct it)",
                   request=OpeningBalanceSerializer, responses={200: OpenApiTypes.OBJECT})
    def post(self, request):
        serializer = OpeningBalanceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            money.set_opening_balance(data["account"], data["amount"], data["date"], request.user, request=request)
        except money.MoneyError as error:
            raise ValidationError({"detail": str(error)}) from None
        return Response({"accounts": accounts_data()})


class AdminTransferView(APIView):
    permission_classes = [IsAdminRole]

    @extend_schema(tags=TAGS, summary="Record money moved from one account to the other",
                   request=TransferSerializer, responses={201: OpenApiTypes.OBJECT})
    def post(self, request):
        serializer = TransferSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            money.transfer(
                data["from_account"],
                data["to_account"],
                data["amount"],
                charge=data["charge"],
                occurred_on=data.get("date"),
                reference=data["reference"],
                user=request.user,
                request=request,
            )
        except money.MoneyError as error:
            raise ValidationError({"detail": str(error)}) from None
        return Response({"accounts": accounts_data()}, status=201)


class CreditSerializer(serializers.Serializer):
    minutes = serializers.IntegerField(min_value=1, max_value=100_000)
    reason = serializers.CharField(max_length=200)


class AdminOverviewView(APIView):
    """The Overview tab: every institution's month, revenue by month, and recent minute credits."""

    permission_classes = [IsAdminRole]

    @extend_schema(tags=TAGS, summary="Institutions at a glance, revenue by month and minute credits",
                   responses={200: OpenApiTypes.OBJECT})
    def get(self, request):
        return Response(
            {
                "institutions": overview.institutions(),
                "revenue": overview.revenue(),
                "credits": overview.recent_credits(),
            }
        )


class AdminCreditView(APIView):
    permission_classes = [IsAdminRole]

    @extend_schema(tags=TAGS, summary="Give an institution minutes back (they come off this month's charge)",
                   request=CreditSerializer, responses={201: OpenApiTypes.OBJECT})
    def post(self, request, pk):
        from apps.institutions.models import InstitutionProfile

        institution = get_object_or_404(InstitutionProfile, pk=pk)
        serializer = CreditSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            services.credit_minutes(
                institution,
                serializer.validated_data["minutes"],
                serializer.validated_data["reason"],
                request.user,
                request=request,
            )
        except services.BillingError as error:
            raise ValidationError({"detail": str(error)}) from None
        return Response({"credits": overview.recent_credits()}, status=201)
