import logging

from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.exceptions import APIException, NotFound, ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.billing import deaf_pricing
from apps.core.permissions import IsDeafUser, IsInterpreter

from django.conf import settings
from django.db import IntegrityError

from . import payments, services
from .models import BankAccount, PaymentMethod, WalletEntry
from .providers import ProviderError, ProviderNotConfigured, get_provider
from .serializers import (
    BankAccountSerializer,
    EntrySerializer,
    PaymentMethodSerializer,
    PaymentsSerializer,
    PayoutRequestSerializer,
    TopUpRequestSerializer,
    WalletSerializer,
    entry_data,
)

logger = logging.getLogger(__name__)
TAGS = ["Wallet"]


class PaymentsUnavailable(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = "Payments are not available yet."
    default_code = "payments_unavailable"


class ProviderUnavailable(APIException):
    status_code = status.HTTP_502_BAD_GATEWAY
    default_detail = "The payment provider could not be reached. Try again in a moment."
    default_code = "provider_unavailable"


class WalletView(APIView):
    permission_classes = [IsDeafUser | IsInterpreter]

    @extend_schema(
        tags=TAGS,
        summary="My wallet: balance and recent entries",
        responses={200: WalletSerializer},
    )
    def get(self, request):
        balance = services.balance(request.user)
        rate = deaf_pricing.rate_per_minute()
        return Response(
            {
                "currency": "UGX",
                "payments_available": get_provider().is_configured,
                **balance,
                "earning_wait_days": settings.INTERPRETER_EARNING_WAIT_DAYS,
                "rate_per_minute": rate,
                "minimum_to_start": settings.WALLET_MIN_START_MINUTES * rate,
                "minutes_available": balance["available"] // rate if rate else 0,
                "trial_calls_left": deaf_pricing.trial_calls_left(request.user),
                "free_minutes": settings.BILLING_TRIAL_CALL_MINUTES,
                "transactions": [
                    entry_data(e) for e in services.recent_entries(request.user)
                ],
            }
        )


class PaymentsView(APIView):
    permission_classes = [IsDeafUser]

    @extend_schema(
        tags=TAGS,
        summary="My payments: totals and the history of what sessions cost",
        responses={200: PaymentsSerializer},
    )
    def get(self, request):
        rows = payments.history(request.user)
        return Response(
            {
                "currency": "UGX",
                "free_minutes": settings.BILLING_TRIAL_CALL_MINUTES,
                "trial_calls_left": deaf_pricing.trial_calls_left(request.user),
                "rate_per_minute": deaf_pricing.rate_per_minute(),
                "summary": payments.summary(rows),
                "history": rows,
            }
        )


class PaymentMethodListCreateView(APIView):
    permission_classes = [IsDeafUser]

    @extend_schema(
        tags=TAGS,
        summary="My saved mobile money numbers",
        responses={200: PaymentMethodSerializer(many=True)},
    )
    def get(self, request):
        methods = request.user.payment_methods.all()
        return Response(PaymentMethodSerializer(methods, many=True).data)

    @extend_schema(
        tags=TAGS,
        summary="Save a mobile money number",
        description="The first number saved is selected straight away.",
        request=PaymentMethodSerializer,
        responses={201: PaymentMethodSerializer},
    )
    def post(self, request):
        serializer = PaymentMethodSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            method = payments.add_method(
                request.user, data["network"], data["phone_number"]
            )
        except IntegrityError:
            raise ValidationError(
                {"phone_number": ["You have already saved this number."]}
            ) from None
        return Response(
            PaymentMethodSerializer(method).data, status=status.HTTP_201_CREATED
        )


class PaymentMethodDetailView(APIView):
    permission_classes = [IsDeafUser]

    def _method(self, request, pk):
        method = PaymentMethod.objects.filter(user=request.user, pk=pk).first()
        if method is None:
            raise NotFound()
        return method

    @extend_schema(
        tags=TAGS,
        summary="Edit a saved number, or select it",
        request=PaymentMethodSerializer,
        responses={200: PaymentMethodSerializer},
    )
    def patch(self, request, pk):
        method = self._method(request, pk)
        serializer = PaymentMethodSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            if "network" in data:
                method.network = data["network"]
            if "phone_number" in data:
                method.phone_number = data["phone_number"]
            method.save(update_fields=["network", "phone_number"])
        except IntegrityError:
            raise ValidationError(
                {"phone_number": ["You have already saved this number."]}
            ) from None
        if data.get("is_selected"):
            payments.select_method(method)
        method.refresh_from_db()
        return Response(PaymentMethodSerializer(method).data)

    @extend_schema(tags=TAGS, summary="Remove a saved number", responses={204: None})
    def delete(self, request, pk):
        payments.remove_method(self._method(request, pk))
        return Response(status=status.HTTP_204_NO_CONTENT)


class TopUpCreateView(APIView):
    permission_classes = [IsDeafUser]

    @extend_schema(
        tags=TAGS,
        summary="Top up my wallet by mobile money",
        description=(
            "Sends an approval request to the phone. The entry stays `pending` until the person "
            "approves it; poll `GET topups/<reference>/`."
        ),
        request=TopUpRequestSerializer,
        responses={201: EntrySerializer},
    )
    def post(self, request):
        serializer = TopUpRequestSerializer(
            data=request.data, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            entry = services.start_topup(
                request.user, data["amount"], data["phone_number"], data["network"]
            )
        except ProviderNotConfigured:
            raise PaymentsUnavailable() from None
        except ProviderError:
            raise ProviderUnavailable() from None
        return Response(entry_data(entry), status=status.HTTP_201_CREATED)


class TopUpDetailView(APIView):
    permission_classes = [IsDeafUser]

    @extend_schema(
        tags=TAGS,
        summary="Check a top-up",
        description="Asks the provider about a waiting top-up, so it settles even if its webhook is late.",
        responses={200: EntrySerializer},
    )
    def get(self, request, reference):
        entry = WalletEntry.objects.filter(
            user=request.user, reference=reference, kind=WalletEntry.Kind.TOPUP
        ).first()
        if entry is None:
            raise NotFound()
        return Response(entry_data(services.refresh_topup(entry)))


class PayoutCreateView(APIView):
    permission_classes = [IsInterpreter | IsDeafUser]

    @extend_schema(
        tags=TAGS,
        summary="Ask for money to be paid out: an interpreter's earnings, or a Deaf user's unused wallet money",
        description="The money is held straight away and an administrator sends it.",
        request=PayoutRequestSerializer,
        responses={201: EntrySerializer},
    )
    def post(self, request):
        serializer = PayoutRequestSerializer(
            data=request.data, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            entry = services.request_payout(
                request.user,
                data["amount"],
                data["phone_number"],
                data["network"],
                bank_details=data.get("bank_details", ""),
            )
        except services.InsufficientFunds:
            raise ValidationError(
                {"amount": ["You do not have enough in your wallet."]}
            ) from None
        return Response(entry_data(entry), status=status.HTTP_201_CREATED)


class BankAccountView(APIView):
    """Where payouts go when the person chooses a bank account instead of mobile money."""

    permission_classes = [IsInterpreter | IsDeafUser]

    @extend_schema(
        tags=TAGS, summary="My bank details for payouts (null if none)", responses={200: BankAccountSerializer}
    )
    def get(self, request):
        account = BankAccount.objects.filter(user=request.user).first()
        return Response(BankAccountSerializer(account).data if account else None)

    @extend_schema(tags=TAGS, summary="Save my bank details for payouts", request=BankAccountSerializer,
                   responses={200: BankAccountSerializer})
    def put(self, request):
        serializer = BankAccountSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        account, _ = BankAccount.objects.update_or_create(user=request.user, defaults=serializer.validated_data)
        return Response(BankAccountSerializer(account).data)


class FlutterwaveWebhookView(APIView):
    """Flutterwave tells us a payment changed. We only believe it after asking Flutterwave ourselves."""

    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(exclude=True)
    def post(self, request):
        provider = get_provider()
        if not provider.webhook_is_genuine(request.headers.get("verif-hash")):
            return Response(status=status.HTTP_401_UNAUTHORIZED)
        data = request.data.get("data") if isinstance(request.data, dict) else None
        reference = data.get("tx_ref") if isinstance(data, dict) else None
        if not reference:
            return Response(status=status.HTTP_200_OK)
        if not WalletEntry.objects.filter(reference=reference).exists():
            return Response(
                status=status.HTTP_200_OK
            )  # not ours; stop it being retried
        try:
            services.settle_topup(reference, provider.verify(reference))
        except ProviderError:
            logger.warning(
                "Could not verify wallet payment %s; it will be retried.", reference
            )
            return Response(
                status=status.HTTP_502_BAD_GATEWAY
            )  # so Flutterwave retries
        return Response(status=status.HTTP_200_OK)
