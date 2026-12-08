"""Staff can reach their institution's administrators ("Message your administrator").

Until now a staff member's only way to ask for help was SignConnect's support. Now staff see who their
administrators are and can write to them: every active administrator gets the message in the app, on the
dashboard (alerts feed) and by email, and replying to the email goes straight back to the staff member.
"""

import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status
from rest_framework.exceptions import Throttled
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.emailing import branded_html, send_branded_email
from apps.core.permissions import IsApprovedInstitution, IsInstitutionStaffMember, user_institution
from apps.notifications.services import create_notification

from .models import InstitutionAlert, InstitutionStaff, StaffMessage, StaffRole

logger = logging.getLogger(__name__)

MESSAGES_PER_HOUR = 10


def administrators(institution):
    return [
        membership.user
        for membership in InstitutionStaff.objects.select_related("user")
        .filter(institution=institution, role=StaffRole.ADMIN, is_active=True, revoked_at__isnull=True)
        .order_by("user__full_name")
    ]


class AdministratorSerializer(serializers.Serializer):
    name = serializers.CharField(source="full_name")
    email = serializers.EmailField()


class AdminMessageSerializer(serializers.Serializer):
    subject = serializers.CharField(max_length=150)
    message = serializers.CharField(max_length=3000)


def _dashboard():
    return f"{settings.FRONTEND_URL.rstrip('/')}/dashboard/institution"


def send_to_administrators(staff_message):
    """Tell every administrator: notification, dashboard alert and an email they can reply to."""
    institution = staff_message.institution
    admins = administrators(institution)
    InstitutionAlert.objects.create(
        institution=institution,
        title=f"Message from {staff_message.sender_name}",
        message=f"{staff_message.subject}: {staff_message.message[:300]}",
        severity=InstitutionAlert.Severity.INFO,
    )
    for admin in admins:
        create_notification(
            user=admin,
            title=f"Message from {staff_message.sender_name}: {staff_message.subject}",
            body=staff_message.message[:300],
            data={"screen": "home"},
        )
    body = (
        f"Hello,\n\n{staff_message.sender_name}, a member of your staff at {institution.organisation_name}, "
        f"sent you a message on SignConnect.\n\nSubject: {staff_message.subject}\n\n{staff_message.message}\n\n"
        + (
            f"Reply to this email to answer {staff_message.sender_name} directly.\n"
            if staff_message.sender_email
            else ""
        )
    )
    subject = f"Message from {staff_message.sender_name}: {staff_message.subject}"

    def send():
        for admin in admins:
            if not admin.email:
                continue
            try:
                html = branded_html(body, icon="invite", button=("Open SignConnect", _dashboard()))
                send_branded_email(
                    subject, body, html, admin.email, admin.full_name, log=logger, reply_to=staff_message.sender_email
                )
            except Exception:  # email down: the notification and the alert are there anyway
                logger.exception("staff_message_email_failed message=%s", staff_message.pk)

    transaction.on_commit(send)
    return len(admins)


class InstitutionAdministratorsView(APIView):
    """Who the institution's administrators are (names and emails), for its staff and administrators."""

    permission_classes = [IsApprovedInstitution]

    @extend_schema(tags=["Institutions"], responses={200: AdministratorSerializer(many=True)})
    def get(self, request):
        return Response(AdministratorSerializer(administrators(user_institution(request.user)), many=True).data)


class AdminMessageView(APIView):
    """POST {"subject", "message"}: a staff member writes to their institution's administrators."""

    permission_classes = [IsInstitutionStaffMember]

    @extend_schema(tags=["Institutions"], request=AdminMessageSerializer, responses={201: None})
    def post(self, request):
        body = AdminMessageSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        recent = StaffMessage.objects.filter(
            sender=request.user, created_at__gte=timezone.now() - timedelta(hours=1)
        ).count()
        if recent >= MESSAGES_PER_HOUR:
            raise Throttled(detail="You have sent a lot of messages in the last hour. Please try again later.")
        institution = user_institution(request.user)
        with transaction.atomic():
            staff_message = StaffMessage.objects.create(
                institution=institution,
                sender=request.user,
                sender_name=request.user.full_name,
                sender_email=request.user.email or "",
                subject=body.validated_data["subject"].strip(),
                message=body.validated_data["message"].strip(),
            )
            sent_to = send_to_administrators(staff_message)
        return Response({"id": staff_message.pk, "sent_to": sent_to}, status=status.HTTP_201_CREATED)
