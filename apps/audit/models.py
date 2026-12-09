from django.conf import settings
from django.db import models


class AuditLog(models.Model):
    """A record of something an administrator or user did that the platform must be able to account for.

    Administrator sign-ins (V2-064), institution lifecycle changes, institution staff changes (V2-006),
    interpreter requests and offers (V2-009, V2-010, V2-024), live-session flags (V2-047), and billing.
    Add an `Event` when another action needs recording. Entries are written by `apps.audit.services.record`
    and are read-only in the admin site.
    """

    class Event(models.TextChoices):
        ADMIN_SIGN_IN = "admin_sign_in", "Administrator signed in"
        INSTITUTION_CREATED = (
            "institution_created",
            "Administrator created an institution",
        )
        INSTITUTION_APPROVED = "institution_approved", "Institution approved"
        INSTITUTION_REJECTED = "institution_rejected", "Institution rejected"
        INSTITUTION_DEACTIVATED = "institution_deactivated", "Institution deactivated"
        INSTITUTION_ACTIVATED = "institution_activated", "Institution reactivated"
        INTERPRETER_APPROVED = "interpreter_approved", "Interpreter approved"
        ADMIN_ACTIVATED_USER = "admin_activated_user", "Administrator reactivated a user"
        ADMIN_DEACTIVATED_USER = "admin_deactivated_user", "Administrator deactivated a user"
        ADMIN_DELETED_USER = "admin_deleted_user", "Administrator deleted a user"
        STAFF_CREATED = "staff_created", "Institution staff account created"
        STAFF_UPDATED = "staff_updated", "Institution staff account changed"
        STAFF_REVOKED = "staff_revoked", "Institution staff access revoked"
        STAFF_REINSTATED = "staff_reinstated", "Institution staff access reinstated"
        REQUEST_CREATED = "request_created", "Interpreter request created"
        REQUEST_OFFERED = "request_offered", "Interpreter request offered to an interpreter"
        REQUEST_CANCELLED = "request_cancelled", "Interpreter request cancelled"
        REQUEST_FAILED = "request_failed", "Interpreter request failed (no interpreter in time)"
        OFFER_ACCEPTED = "offer_accepted", "Interpreter accepted a request"
        OFFER_DECLINED = "offer_declined", "Interpreter declined a request"
        OFFER_EXPIRED = "offer_expired", "Offer to an interpreter expired unanswered"
        CALL_CONNECTED = "call_connected", "Video call connected"
        CALL_ENDED = "call_ended", "Video call ended"
        CALL_FAILED = "call_failed", "Video call failed (never connected in time)"
        CALL_DISCONNECTED = "call_disconnected", "Participant's connection dropped during a video call"
        SESSION_FLAGGED = "session_flagged", "Administrator flagged a live session for follow-up"
        SESSION_FLAG_CLEARED = "session_flag_cleared", "Administrator cleared a session's follow-up flag"
        SESSION_ACKNOWLEDGED = "session_acknowledged", "Administrator marked a live session's warnings as seen"
        PLAN_SAVED = "plan_saved", "Administrator created or changed a price plan"
        SUBSCRIPTION_STARTED = "subscription_started", "Institution started a subscription"
        SUBSCRIPTION_CHANGED = "subscription_changed", "Institution changed its subscription plan"
        SUBSCRIPTION_CANCELLED = "subscription_cancelled", "Institution cancelled its subscription"
        INVOICE_ISSUED = "invoice_issued", "Invoice issued"
        INVOICE_PAID = "invoice_paid", "Administrator marked an invoice paid"
        INVOICE_CANCELLED = "invoice_cancelled", "Administrator cancelled an invoice"
        INVOICE_FDN_RECORDED = "invoice_fdn_recorded", "Administrator recorded an invoice's EFRIS number"
        TOPUP_BOUGHT = "topup_bought", "Institution bought extra minutes"
        INVOICE_WHT_CERTIFICATE = "invoice_wht_certificate", "Administrator recorded a WHT certificate"
        PAYOUT_SENT = "payout_sent", "Administrator marked an interpreter payout as sent"
        PAYOUT_REJECTED = "payout_rejected", "Administrator rejected an interpreter payout"
        MONEY_OPENING_BALANCE = "money_opening_balance", "Administrator set an account's opening balance"
        MONEY_TRANSFER = "money_transfer", "Administrator recorded money moved between SignConnect's accounts"
        MINUTES_CREDITED = "minutes_credited", "Administrator gave an institution minutes back"
        ONE_OFF_ACCEPTED = "one_off_accepted", "Administrator accepted a one-off booking request"
        ONE_OFF_DECLINED = "one_off_declined", "Administrator declined a one-off booking request"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        on_delete=models.SET_NULL,
        related_name="audit_logs",
    )
    # The account the action was done to, when that is not `user` (e.g. the staff member who was revoked).
    target_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    event = models.CharField(
        max_length=40,
        choices=Event.choices,
        db_index=True,
    )
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    # Extra facts about the action, e.g. {"request_id": 12, "reason": "REQUESTER_DISCONNECTED"}.
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"{self.get_event_display()} - {self.user} ({self.created_at:%Y-%m-%d %H:%M})"
