"""The administrator's payouts page: interpreters' requests to take their earnings out, and settling them.

A payout request holds the money in the interpreter's wallet straight away (services.request_payout). An
administrator sends it by mobile money outside the app, then marks it sent here, or rejects it, which puts
the money back into the interpreter's balance. Each decision is recorded in the audit log.
"""

from django.db.models import Count, Sum
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers, status
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.administration.views import IsAdminUserPermission
from apps.audit import services as audit
from apps.audit.models import AuditLog

from apps.billing.models import MoneyAccount

from . import services
from .models import WalletEntry

TAGS = ["Administration"]
STATUSES = {
    "pending": WalletEntry.Status.PENDING,
    "completed": WalletEntry.Status.COMPLETED,
    "failed": WalletEntry.Status.FAILED,
}


def payouts():
    return WalletEntry.objects.filter(kind=WalletEntry.Kind.PAYOUT).select_related("user", "money_movement")


class AdminPayoutSerializer(serializers.ModelSerializer):
    interpreter_id = serializers.IntegerField(source="user_id")
    interpreter_name = serializers.CharField(source="user.full_name")
    amount = serializers.SerializerMethodField()
    status = serializers.CharField()
    requested_at = serializers.DateTimeField(source="created_at")
    settled_at = serializers.DateTimeField(source="completed_at")

    class Meta:
        model = WalletEntry
        fields = [
            "id",
            "reference",
            "interpreter_id",
            "interpreter_name",
            "amount",
            "method",
            "network",
            "phone_number",
            "bank_details",
            "transfer_charge",
            "sent_from",
            "status",
            "failure_reason",
            "provider_ref",
            "requested_at",
            "settled_at",
        ]

    method = serializers.SerializerMethodField()
    sent_from = serializers.SerializerMethodField()

    def get_method(self, entry):
        return "bank" if entry.bank_details else "mobile_money"

    def get_sent_from(self, entry):
        movement = getattr(entry, "money_movement", None)
        return movement.account if movement else ""

    def get_amount(self, entry):
        return -entry.amount  # stored as money going out; shown as the amount to send


class SettleSerializer(serializers.Serializer):
    provider_ref = serializers.CharField(required=False, allow_blank=True, max_length=64, default="")
    reason = serializers.CharField(required=False, allow_blank=True, max_length=200, default="")
    # Marking it sent: which of SignConnect's accounts it was sent from, and what sending it cost (the
    # interpreter receives the amount less the charge).
    sent_from = serializers.ChoiceField(choices=MoneyAccount.choices, required=False)
    transfer_charge = serializers.IntegerField(min_value=0, required=False, default=0)


class AdminPayoutListView(APIView):
    permission_classes = [IsAdminUserPermission]

    @extend_schema(
        tags=TAGS,
        summary="Interpreter payout requests",
        parameters=[
            OpenApiParameter("status", str, description="pending (default), completed, failed or all")
        ],
    )
    def get(self, request):
        wanted = request.query_params.get("status", "pending")
        if wanted != "all" and wanted not in STATUSES:
            raise ValidationError({"status": ["Use pending, completed, failed or all."]})
        waiting = (
            payouts()
            .filter(status=WalletEntry.Status.PENDING)
            .aggregate(count=Count("id"), total=Sum("amount"))
        )
        rows = payouts() if wanted == "all" else payouts().filter(status=STATUSES[wanted])
        # Oldest first for the waiting ones (they should be paid in order); newest first for the rest.
        rows = (
            rows.order_by("created_at", "id") if wanted == "pending" else rows.order_by("-created_at", "-id")
        )
        return Response(
            {
                "summary": {"pending_count": waiting["count"], "pending_amount": -(waiting["total"] or 0)},
                "results": AdminPayoutSerializer(rows[:200], many=True).data,
            }
        )


class _SettleView(APIView):
    permission_classes = [IsAdminUserPermission]
    event = None

    def settle(self, entry, data):
        raise NotImplementedError

    def post(self, request, pk):
        entry = payouts().filter(pk=pk).first()
        if entry is None:
            raise NotFound("We could not find that payout.")
        if entry.status != WalletEntry.Status.PENDING:
            raise ValidationError({"detail": "This payout has already been settled."})
        serializer = SettleSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        settled = self.settle(entry, serializer.validated_data)
        if settled is None:  # settled by someone else a moment ago
            raise ValidationError({"detail": "This payout has already been settled."})
        audit.record(
            self.event,
            request.user,
            request,
            target_user=entry.user,
            details={
                "payout": entry.reference,
                "amount": -entry.amount,
                **(
                    {"sent_from": serializer.validated_data["sent_from"],
                     "transfer_charge": serializer.validated_data["transfer_charge"]}
                    if serializer.validated_data.get("sent_from")
                    else {}
                ),
            },
        )
        entry.refresh_from_db()
        return Response(AdminPayoutSerializer(entry).data, status=status.HTTP_200_OK)


class AdminPayoutCompleteView(_SettleView):
    event = AuditLog.Event.PAYOUT_SENT

    @extend_schema(tags=TAGS, summary="Mark a payout as sent", request=SettleSerializer)
    def post(self, request, pk):
        return super().post(request, pk)

    def settle(self, entry, data):
        if not data.get("sent_from"):
            raise ValidationError({"sent_from": ["Choose the account it was sent from."]})
        try:
            return services.complete_payout(
                entry.pk,
                provider_ref=data["provider_ref"],
                sent_from=data["sent_from"],
                transfer_charge=data["transfer_charge"],
                user=self.request.user,
            )
        except services.PayoutError as error:
            raise ValidationError({"transfer_charge": [str(error)]}) from None


class AdminPayoutRejectView(_SettleView):
    event = AuditLog.Event.PAYOUT_REJECTED

    @extend_schema(
        tags=TAGS,
        summary="Reject a payout (the money goes back to the interpreter)",
        request=SettleSerializer,
    )
    def post(self, request, pk):
        return super().post(request, pk)

    def settle(self, entry, data):
        return services.reject_payout(entry.pk, data["reason"] or "Not approved")
