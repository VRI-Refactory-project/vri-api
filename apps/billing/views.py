"""Billing endpoints. Institution administrators manage their own institution's subscription and see its
invoices; SignConnect administrators manage plans and all invoices. Staff never see billing at all."""

from django.conf import settings
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.audit import services as audit
from apps.audit.models import AuditLog
from apps.core.permissions import (
    IsAdminRole,
    IsApprovedInstitution,
    IsDeafUser,
    user_institution,
    user_staff_membership,
)

from . import charging, company, deaf_pricing, pdf, services
from .models import BillingDetails, BillingPeriod, Invoice, Plan
from .serializers import (
    WhtCertificateSerializer,
    UsageSerializer,
    BillingDetailsSerializer,
    DeafRateSerializer,
    FdnSerializer,
    InvoiceSerializer,
    PlanSerializer,
    ReasonSerializer,
    ReferenceSerializer,
    SubscribeSerializer,
    SubscriptionSerializer,
)


class IsInstitutionBillingAdmin(IsApprovedInstitution):
    """An administrator of an approved institution. Staff get a 403 with code billing_admin_required."""

    def has_permission(self, request, view):
        if not super().has_permission(request, view):
            return False
        from apps.institutions.models import StaffRole

        if user_staff_membership(request.user).role != StaffRole.ADMIN:
            raise PermissionDenied(
                {
                    "detail": "Only your institution's administrators can see billing.",
                    "code": "billing_admin_required",
                }
            )
        return True


def _error(error):
    return ValidationError({"detail": str(error)})


def _pdf_response(content, filename):
    response = HttpResponse(content, content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


# --- institution administrator ---------------------------------------------------------------------


class PlanListView(APIView):
    """The plans an institution can choose (institution administrators and SignConnect administrators)."""

    permission_classes = [IsInstitutionBillingAdmin | IsAdminRole]

    @extend_schema(tags=["Billing"], responses={200: PlanSerializer(many=True)})
    def get(self, request):
        return Response(PlanSerializer(services.active_plans(), many=True).data)


class DeafRateView(APIView):
    """What a Deaf user's own sessions cost: the Starter price per minute, and free trial calls left."""

    permission_classes = [IsDeafUser]

    @extend_schema(tags=["Billing"], responses={200: DeafRateSerializer})
    def get(self, request):
        data = {
            "rate_per_minute": deaf_pricing.rate_per_minute(),
            "trial_calls_left": deaf_pricing.trial_calls_left(request.user),
            "trial_call_minutes": settings.BILLING_TRIAL_CALL_MINUTES,
        }
        return Response(DeafRateSerializer(data).data)


class SubscriptionView(APIView):
    """GET: the institution's subscription (null when it has none). POST: start one."""

    permission_classes = [IsInstitutionBillingAdmin]

    @extend_schema(tags=["Billing"], responses={200: SubscriptionSerializer})
    def get(self, request):
        institution = user_institution(request.user)
        # Every approved institution is on a plan: put it on the default one now if the sweep has not yet.
        subscription = services.ensure_default_subscription(institution) or services.current_subscription(
            institution
        )
        used = services.trial_calls_used(institution)
        return Response(
            {
                "subscription": SubscriptionSerializer(subscription).data if subscription else None,
                "trial": {
                    "calls_total": settings.BILLING_TRIAL_CALLS,
                    "calls_used": min(used, settings.BILLING_TRIAL_CALLS),
                    "calls_left": max(0, settings.BILLING_TRIAL_CALLS - used),
                    "minutes_per_call": settings.BILLING_TRIAL_CALL_MINUTES,
                },
            }
        )

    @extend_schema(tags=["Billing"], request=SubscribeSerializer, responses={201: SubscriptionSerializer})
    def post(self, request):
        body = SubscribeSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            subscription = services.subscribe(
                user_institution(request.user),
                body.validated_data["plan"],
                body.validated_data["billing_period"],
                request.user,
                request=request,
            )
        except services.BillingError as error:
            raise _error(error) from None
        return Response(SubscriptionSerializer(subscription).data, status=201)


class ChangePlanView(APIView):
    permission_classes = [IsInstitutionBillingAdmin]

    @extend_schema(tags=["Billing"], request=SubscribeSerializer, responses={200: SubscriptionSerializer})
    def post(self, request):
        body = SubscribeSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        subscription = services.current_subscription(user_institution(request.user))
        if subscription is None:
            raise ValidationError({"detail": "Your institution has no subscription yet."})
        try:
            subscription = services.change_plan(
                subscription, body.validated_data["plan"], body.validated_data["billing_period"], request.user,
                request=request,
            )
        except services.BillingError as error:
            raise _error(error) from None
        return Response(SubscriptionSerializer(subscription).data)


class CancelSubscriptionView(APIView):
    permission_classes = [IsInstitutionBillingAdmin]

    @extend_schema(tags=["Billing"], request=None, responses={200: SubscriptionSerializer})
    def post(self, request):
        subscription = services.current_subscription(user_institution(request.user))
        if subscription is None:
            raise ValidationError({"detail": "Your institution has no subscription."})
        try:
            subscription = services.cancel(subscription, request.user, request=request)
        except services.BillingError as error:
            raise _error(error) from None
        return Response(SubscriptionSerializer(subscription).data)


class ResumeSubscriptionView(APIView):
    """Undo a cancellation before the current period ends."""

    permission_classes = [IsInstitutionBillingAdmin]

    @extend_schema(tags=["Billing"], request=None, responses={200: SubscriptionSerializer})
    def post(self, request):
        subscription = services.current_subscription(user_institution(request.user))
        if subscription is None:
            raise ValidationError({"detail": "Your institution has no subscription."})
        try:
            subscription = services.resume(subscription, request.user, request=request)
        except services.BillingError as error:
            raise _error(error) from None
        return Response(SubscriptionSerializer(subscription).data)


class BillingDetailsView(APIView):
    permission_classes = [IsInstitutionBillingAdmin]

    def _details(self, request):
        details, _ = BillingDetails.objects.get_or_create(institution=user_institution(request.user))
        return details

    @extend_schema(tags=["Billing"], responses={200: BillingDetailsSerializer})
    def get(self, request):
        details = self._details(request)
        data = BillingDetailsSerializer(details).data
        data["default_email"] = details.institution.user.email
        data["institution_name"] = details.institution.organisation_name
        return Response(data)

    @extend_schema(tags=["Billing"], request=BillingDetailsSerializer, responses={200: BillingDetailsSerializer})
    def patch(self, request):
        serializer = BillingDetailsSerializer(self._details(request), data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return self.get(request)


class UsageView(APIView):
    """This month's minutes against the plan (the trial's during the trial), by staff member, and the
    sessions. {"usage": null} when the institution has no plan."""

    permission_classes = [IsInstitutionBillingAdmin]

    @extend_schema(tags=["Billing"], responses={200: UsageSerializer})
    def get(self, request):
        data = charging.usage(user_institution(request.user))
        return Response({"usage": UsageSerializer(data).data if data else None})


class InvoiceListView(APIView):
    permission_classes = [IsInstitutionBillingAdmin]

    @extend_schema(tags=["Billing"], responses={200: InvoiceSerializer(many=True)})
    def get(self, request):
        invoices = Invoice.objects.filter(institution=user_institution(request.user)).prefetch_related("lines")
        return Response(InvoiceSerializer(invoices, many=True).data)


class InvoicePdfView(APIView):
    """The invoice as a PDF: the institution's own administrators, or any SignConnect administrator."""

    permission_classes = [IsInstitutionBillingAdmin | IsAdminRole]

    @extend_schema(tags=["Billing"], responses={(200, "application/pdf"): OpenApiTypes.BINARY})
    def get(self, request, pk):
        invoices = Invoice.objects.prefetch_related("lines")
        if not IsAdminRole().has_permission(request, self):
            invoices = invoices.filter(institution=user_institution(request.user))
        invoice = get_object_or_404(invoices, pk=pk)
        return _pdf_response(pdf.invoice_pdf(invoice), f"{invoice.number}.pdf")


class ProformaPdfView(APIView):
    """A quote for a plan (?plan=<id>), so the institution can raise a purchase order. Billing is monthly."""

    permission_classes = [IsInstitutionBillingAdmin]

    @extend_schema(
        tags=["Billing"],
        parameters=[
            OpenApiParameter("plan", OpenApiTypes.INT),
            OpenApiParameter("period", OpenApiTypes.STR, enum=[BillingPeriod.MONTHLY]),
        ],
        responses={(200, "application/pdf"): OpenApiTypes.BINARY},
    )
    def get(self, request):
        plan_id = request.query_params.get("plan", "")
        period = BillingPeriod.MONTHLY
        if not plan_id.isdigit():
            raise ValidationError({"detail": "Give a plan."})
        plan = get_object_or_404(Plan, pk=int(plan_id), is_active=True)
        institution = user_institution(request.user)
        bill_to = services._bill_to(institution)
        price = plan.monthly_price
        included = f"{plan.minutes_per_month:,} minutes included" if plan.minutes_per_month else "no minutes included"
        description = (
            f"{plan.name} plan, one month: {included}, then UGX {plan.rate_per_minute:,} per minute"
        )
        content = pdf.proforma_pdf(
            institution,
            {k.replace("bill_to_", ""): v for k, v in bill_to.items()},
            plan,
            period,
            description,
            price,
        )
        return _pdf_response(content, f"SignConnect-proforma-{plan.name}-{period}.pdf")


# --- SignConnect administrator ---------------------------------------------------------------------


class AdminPlanListView(APIView):
    permission_classes = [IsAdminRole]

    @extend_schema(tags=["Billing admin"], responses={200: PlanSerializer(many=True)})
    def get(self, request):
        return Response(PlanSerializer(Plan.objects.all(), many=True).data)

    @extend_schema(tags=["Billing admin"], request=PlanSerializer, responses={201: PlanSerializer})
    def post(self, request):
        serializer = PlanSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        plan = serializer.save()
        audit.record(AuditLog.Event.PLAN_SAVED, request.user, request, details={"plan": plan.name, "created": True})
        return Response(PlanSerializer(plan).data, status=201)


class AdminPlanDetailView(APIView):
    permission_classes = [IsAdminRole]

    @extend_schema(tags=["Billing admin"], request=PlanSerializer, responses={200: PlanSerializer})
    def patch(self, request, pk):
        plan = get_object_or_404(Plan, pk=pk)
        serializer = PlanSerializer(plan, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        plan = serializer.save()
        audit.record(
            AuditLog.Event.PLAN_SAVED,
            request.user,
            request,
            details={"plan": plan.name, "changed": sorted(request.data.keys())},
        )
        return Response(PlanSerializer(plan).data)


class AdminInvoiceListView(APIView):
    """All invoices, newest first. ?status=issued|paid|overdue|cancelled|wht_due (paid, WHT certificate still
    to come), ?search= number or institution."""

    permission_classes = [IsAdminRole]

    @extend_schema(
        tags=["Billing admin"],
        parameters=[
            OpenApiParameter("status", OpenApiTypes.STR, enum=[*Invoice.Status.values, "wht_due"]),
            OpenApiParameter("search", OpenApiTypes.STR),
        ],
        responses={200: InvoiceSerializer(many=True)},
    )
    def get(self, request):
        invoices = Invoice.objects.select_related("institution").prefetch_related("lines")
        status = request.query_params.get("status", "")
        if status == "wht_due":
            invoices = invoices.filter(status=Invoice.Status.PAID, wht_amount__gt=0, wht_certificate="")
        elif status:
            if status not in Invoice.Status.values:
                choices = ", ".join([*Invoice.Status.values, "wht_due"])
                raise ValidationError({"status": [f"Give one of: {choices}."]})
            invoices = invoices.filter(status=status)
        search = request.query_params.get("search", "").strip()
        if search:
            invoices = invoices.filter(
                Q(number__icontains=search) | Q(institution__organisation_name__icontains=search)
            )
        return Response(InvoiceSerializer(invoices[:500], many=True).data)


class _AdminInvoiceAction(APIView):
    permission_classes = [IsAdminRole]
    body = None

    def act(self, invoice, data, request):
        raise NotImplementedError

    def post(self, request, pk):
        invoice = get_object_or_404(Invoice, pk=pk)
        body = self.body(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            invoice = self.act(invoice, body.validated_data, request)
        except services.BillingError as error:
            raise _error(error) from None
        invoice = Invoice.objects.select_related("institution").prefetch_related("lines").get(pk=invoice.pk)
        return Response(InvoiceSerializer(invoice).data)


class AdminMarkPaidView(_AdminInvoiceAction):
    body = ReferenceSerializer

    @extend_schema(tags=["Billing admin"], request=ReferenceSerializer, responses={200: InvoiceSerializer})
    def post(self, request, pk):
        return super().post(request, pk)

    def act(self, invoice, data, request):
        return services.mark_paid(
            invoice,
            data["reference"],
            request.user,
            amount_received=data.get("amount_received"),
            wht_amount=data.get("wht_amount", 0),
            wht_certificate=data.get("wht_certificate", ""),
            paid_on=data.get("paid_on"),
            paid_to=data["paid_to"],
            request=request,
        )


class AdminWhtCertificateView(_AdminInvoiceAction):
    """Add the WHT certificate number of a paid invoice, once it arrives."""

    body = WhtCertificateSerializer

    @extend_schema(tags=["Billing admin"], request=WhtCertificateSerializer, responses={200: InvoiceSerializer})
    def post(self, request, pk):
        return super().post(request, pk)

    def act(self, invoice, data, request):
        return services.record_wht_certificate(invoice, data["certificate"], request.user, request=request)


class AdminRecordFdnView(_AdminInvoiceAction):
    body = FdnSerializer

    @extend_schema(tags=["Billing admin"], request=FdnSerializer, responses={200: InvoiceSerializer})
    def post(self, request, pk):
        return super().post(request, pk)

    def act(self, invoice, data, request):
        return services.record_fdn(invoice, data["fdn"], request.user, request=request)


class AdminCancelInvoiceView(_AdminInvoiceAction):
    body = ReasonSerializer

    @extend_schema(tags=["Billing admin"], request=ReasonSerializer, responses={200: InvoiceSerializer})
    def post(self, request, pk):
        return super().post(request, pk)

    def act(self, invoice, data, request):
        return services.cancel_invoice(invoice, data["reason"], request.user, request=request)


class AdminCompanyDetailsView(APIView):
    """SignConnect's invoice details, and which ones are still placeholders (for the warning banner)."""

    permission_classes = [IsAdminRole]

    @extend_schema(tags=["Billing admin"], responses={200: OpenApiTypes.OBJECT})
    def get(self, request):
        details = company.company_details()
        details["bank"] = [{"label": label, "value": value} for label, value in details["bank"]]
        details["airtel"] = [{"label": label, "value": value} for label, value in details["airtel"]]
        return Response(details)
