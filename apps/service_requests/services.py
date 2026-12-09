"""Creating, offering and cancelling service requests."""

from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Case, IntegerField, Q, Value, When
from django.utils import timezone

from apps.audit import services as audit
from apps.audit.models import AuditLog
from apps.core.permissions import user_institution
from apps.interpreters.models import InterpreterProfile, Specialisation
from apps.interpreters.routing import pick_candidates
from apps.notifications.models import Notification
from apps.notifications.services import create_notification, send_expo_push
from apps.notifications.web_push import send_web_push
from apps.service_requests.call_tokens import end_room
from apps.service_requests.models import OPEN_STATUSES, RequestOffer, ServiceRequest
from apps.service_requests.status_broadcast import broadcast_status
from apps.service_requests.status_labels import push_for

User = get_user_model()


def send_due_offer_reminders() -> int:
    """Send reminders for pending offers nearing expiration."""
    now = timezone.now()
    lead_time = getattr(settings, "INTERPRETER_OFFER_REMINDER_LEAD_TIME", 15)
    reminder_threshold = now + timedelta(seconds=lead_time)

    candidate_ids = list(
        RequestOffer.objects.filter(
            outcome=RequestOffer.Outcome.PENDING,
            expires_at__gt=now,
            expires_at__lte=reminder_threshold,
            reminder_sent_at__isnull=True,
        ).values_list("pk", flat=True)
    )

    sent_count = 0

    for offer_id in candidate_ids:
        with transaction.atomic():
            offer = (
                RequestOffer.objects.select_for_update(skip_locked=True)
                .filter(
                    pk=offer_id,
                    outcome=RequestOffer.Outcome.PENDING,
                    expires_at__gt=timezone.now(),
                    reminder_sent_at__isnull=True,
                )
                .first()
            )

            if offer is None:
                continue

            # Save the reminder notification before marking the offer.
            create_notification(
                user=offer.interpreter.user,
                title="Offer Expiring Soon!",
                body="You have a pending service request offer expiring shortly.",
                category="offer_reminder",
                data={
                    "request_id": str(offer.service_request_id),
                    "offer_id": str(offer.id),
                },
            )

            offer.reminder_sent_at = timezone.now()
            offer.save(update_fields=["reminder_sent_at"])
            sent_count += 1

    return sent_count


class OpenRequestExists(Exception):
    """The person already has a request that is still looking for an interpreter."""


class NotCancellable(Exception):
    """The request has already been accepted, so it can no longer be cancelled."""


class NotEndable(Exception):
    """The session cannot be ended because it never started (not accepted) or was cancelled."""


class InvalidTransition(Exception):
    """A request was asked to move to a status it cannot reach from where it is."""


class OfferNotActive(Exception):
    """The offer can no longer be answered (expired, withdrawn, already answered, or moved on)."""


Status = ServiceRequest.Status

# The moves a request can make (V2-009 BE-03). Anything else is refused by ``check_transition``.
ALLOWED_TRANSITIONS = {
    Status.CREATED: {Status.PENDING, Status.OFFERED, Status.CANCELLED},
    Status.PENDING: {Status.OFFERED, Status.CANCELLED, Status.FAILED},
    Status.OFFERED: {Status.ASSIGNED, Status.OFFERED, Status.PENDING, Status.CANCELLED},
    Status.ASSIGNED: {Status.COMPLETED, Status.CANCELLED},
    Status.COMPLETED: set(),
    Status.CANCELLED: set(),
    Status.FAILED: set(),
}

# A silent requester only loses a request that is still waiting. Once it is offered, the
# disconnect rule no longer applies (V2-009 edge case 2).
DISCONNECT_CANCELLABLE = (Status.CREATED, Status.PENDING)


def check_transition(current, new):
    if new not in ALLOWED_TRANSITIONS[current]:
        raise InvalidTransition(f"A {current} request cannot become {new}.")


def offer_expiry_seconds(priority=ServiceRequest.Priority.NORMAL):
    """How long an interpreter has to answer an offer. Emergencies get less time (V2-024)."""
    if priority == ServiceRequest.Priority.EMERGENCY:
        return getattr(settings, "EMERGENCY_OFFER_EXPIRY_SECONDS", 30)
    return getattr(settings, "REQUEST_OFFER_EXPIRY_SECONDS", 60)


def max_wait_seconds(priority=ServiceRequest.Priority.NORMAL):
    """How long a request may wait for an interpreter before it is marked failed. Emergencies fail sooner (V2-024)."""
    if priority == ServiceRequest.Priority.EMERGENCY:
        return getattr(settings, "EMERGENCY_MAX_WAIT_SECONDS", 120)
    return getattr(settings, "REQUEST_MAX_WAIT_SECONDS", 120)


class EmergencyLimitReached(Exception):
    """This person has made too many emergency requests in the last hour (V2-024)."""


def _check_emergency_limit(requester, now):
    limit = getattr(settings, "EMERGENCY_REQUESTS_PER_HOUR", 3)
    recent = ServiceRequest.objects.filter(
        requester=requester,
        priority=ServiceRequest.Priority.EMERGENCY,
        created_at__gte=now - timedelta(hours=1),
    ).count()
    if recent >= limit:
        raise EmergencyLimitReached()


def create_request(
    *,
    requester,
    specialisation_required=Specialisation.GENERAL,
    description="",
    priority=ServiceRequest.Priority.NORMAL,
    request_key=None,
    request=None,
    check_billing=True,
):
    """Make a request (CREATED) and try to offer it straight away, leaving it OFFERED or PENDING.

    Returns ``(request, created)``. ``created`` is False when ``request_key`` matches a request this
    person already made, in which case that request is returned unchanged.
    ``request`` is the HTTP request, used only for the audit entry's IP address.
    Institution billing (batch 3) may refuse a non-emergency request with BillingBlocked; never an
    emergency. ``check_billing=False`` is for a replacement the system asks for (a booking honoured).
    """
    if request_key:
        existing = ServiceRequest.objects.filter(
            requester=requester, request_key=request_key
        ).first()
        if existing:
            return existing, False

    # An old request that has run out of time must not stop the person asking again.
    for open_request in ServiceRequest.objects.filter(
        requester=requester, status__in=OPEN_STATUSES
    ):
        refresh_request(open_request)

    if priority == ServiceRequest.Priority.EMERGENCY:
        _check_emergency_limit(requester, timezone.now())
    if check_billing:
        from apps.billing.limits import ensure_may_start, ensure_wallet_covers_a_call

        is_emergency = priority == ServiceRequest.Priority.EMERGENCY
        institution = user_institution(requester)
        ensure_may_start(institution, emergency=is_emergency)
        if institution is None:
            ensure_wallet_covers_a_call(requester, emergency=is_emergency)

    try:
        with transaction.atomic():
            service_request = ServiceRequest.objects.create(
                requester=requester,
                # Staff ask on behalf of their institution (V2-013); Deaf users have none.
                institution=user_institution(requester),
                specialisation_required=specialisation_required,
                description=description,
                priority=priority,
                request_key=request_key or None,
                status=Status.CREATED,
            )
            audit.record(
                AuditLog.Event.REQUEST_CREATED,
                requester,
                request,
                details={
                    "request_id": service_request.pk,
                    "context": specialisation_required,
                    "priority": priority,
                    "requester_role": requester.role,
                },
            )
    except IntegrityError:
        # Either they already have an open request, or two copies of the same call arrived together.
        if request_key:
            existing = ServiceRequest.objects.filter(
                requester=requester, request_key=request_key
            ).first()
            if existing:
                return existing, False
        raise OpenRequestExists from None

    if offer_next(service_request) is None:
        check_transition(service_request.status, Status.PENDING)
        service_request.status = Status.PENDING
        service_request.save(update_fields=["status", "updated_at"])
        broadcast_status(service_request)
    service_request.refresh_from_db()
    if priority == ServiceRequest.Priority.EMERGENCY:
        from apps.institutions.alerts import emergency_request_started

        emergency_request_started(service_request)
        # Institution billing: an emergency call while calls are paused for an unpaid invoice is flagged.
        from apps.billing.limits import emergency_started_safely

        emergency_started_safely(service_request)
    return service_request, True


def _offer_message(is_emergency):
    """The notification title and body an interpreter gets for an offer (V2-024)."""
    if is_emergency:
        return (
            "Emergency interpreting request",
            "Someone needs an interpreter urgently. Open the app to accept or decline.",
        )
    return (
        "New interpreting request",
        "A new interpreting request has been offered to you. Open the app to review it.",
    )


def offer_next(service_request, *, now=None):
    """Offer a waiting request to every eligible interpreter at once (V2-022). The first to accept
    gets it, and the other offers close then. Returns the new offers, or None when nobody can take
    it right now and the request stays pending."""
    now = now or timezone.now()
    check_transition(service_request.status, Status.OFFERED)

    # An offer nobody answered in time must not keep the request open. Without this, an old request
    # that nobody is checking on any more would hold up everyone who is offered it.
    expire_stale_offers(now=now)

    # Anyone who has already had this request (declined, expired, or still waiting) is not asked again.
    already_asked = set(service_request.offers.values_list("interpreter_id", flat=True))
    is_emergency = service_request.priority == ServiceRequest.Priority.EMERGENCY
    candidates, fallback = pick_candidates(
        service_request.specialisation_required,
        exclude=already_asked,
        now=now,
        emergency=is_emergency,
    )
    if not candidates:
        return None

    try:
        with transaction.atomic():
            service_request.status = ServiceRequest.Status.OFFERED
            service_request.interpreter = None
            service_request.offered_at = now
            service_request.matched_by_fallback = fallback
            service_request.save()
            broadcast_status(service_request)
            offer_title, offer_body = _offer_message(is_emergency)
            offers = []
            for profile in candidates:
                offer = RequestOffer.objects.create(
                    service_request=service_request,
                    interpreter=profile,
                    offered_at=now,
                    expires_at=now
                    + timedelta(seconds=offer_expiry_seconds(service_request.priority)),
                )
                offers.append(offer)
                create_notification(
                    user=profile.user,
                    title=offer_title,
                    body=offer_body,
                    category=Notification.Category.INCOMING_REQUEST,
                    data={
                        "request_id": service_request.pk,
                        "screen": "request-details",
                        "context": service_request.specialisation_required,
                        "priority": service_request.priority,
                    },
                )
                audit.record(
                    AuditLog.Event.REQUEST_OFFERED,
                    None,
                    target_user=profile.user,
                    details={
                        "request_id": service_request.pk,
                        "requester_id": service_request.requester_id,
                        "matched_by_fallback": fallback,
                    },
                )
            # Send the push only after the offers and notifications are committed.
    except IntegrityError:
        # Another request was offered at the same moment. Read the current state and leave it.
        service_request.refresh_from_db()
        return None

    return offers


def cancel_request(service_request, *, request=None):
    """The requester cancels their open request. Cancelling twice is fine and returns the same result.

    ``request`` is the HTTP request, used only for the audit entry's IP address.
    """
    now = timezone.now()
    with transaction.atomic():
        locked = ServiceRequest.objects.select_for_update().get(pk=service_request.pk)
        if locked.status == ServiceRequest.Status.CANCELLED:
            return locked
        # if locked.status not in OPEN_STATUSES:
        if locked.status not in [*OPEN_STATUSES, ServiceRequest.Status.ASSIGNED]:
            raise NotCancellable
        assigned_interpreter = locked.interpreter
        locked.status = ServiceRequest.Status.CANCELLED
        locked.cancelled_at = now
        locked.cancel_reason = ServiceRequest.CancelReason.REQUESTER_CANCELLED
        locked.interpreter = None
        locked.save()
        broadcast_status(locked)
        if assigned_interpreter:
            _notify(
                assigned_interpreter.user,
                "Session Cancelled",
                "The requester has cancelled this session.",
                {"request_id": locked.pk, "status": "CANCELLED"},
            )
            InterpreterProfile.objects.filter(pk=assigned_interpreter.pk).update(
                is_available=True
            )
        locked.offers.filter(outcome=RequestOffer.Outcome.PENDING).update(
            outcome=RequestOffer.Outcome.WITHDRAWN, responded_at=now
        )
        audit.record(
            AuditLog.Event.REQUEST_CANCELLED,
            locked.requester,
            request,
            details={
                "request_id": locked.pk,
                "reason": ServiceRequest.CancelReason.REQUESTER_CANCELLED,
                "priority": locked.priority,
            },
        )
    return locked


def end_session(service_request, ended_by=None, *, close_room=True):
    """End an accepted session for everyone in it (V2-034).

    The request becomes COMPLETED, its invitations stop working, the video session is marked ended
    and everyone on the session's WebSocket hears about it. The other person gets a push (V2-036), and
    an audit entry records who ended it. Ending twice is fine and changes nothing.
    The LiveKit room is closed once the change is saved, so anyone still in the call is disconnected.
    ``close_room=False`` is for when LiveKit has already closed the room (it emptied), so there is
    nothing left to close.
    """
    now = timezone.now()
    with transaction.atomic():
        locked = ServiceRequest.objects.select_for_update().get(pk=service_request.pk)
        if locked.status == Status.COMPLETED:
            return locked
        if locked.status != Status.ASSIGNED:
            raise NotEndable
        check_transition(locked.status, Status.COMPLETED)
        locked.status = Status.COMPLETED
        locked.ended_at = locked.ended_at or now
        locked.save()

        _end_video_session(locked, now)
        broadcast_status(locked)
        push_status(locked, skip_user=ended_by)
        if locked.interpreter_id:
            InterpreterProfile.objects.filter(pk=locked.interpreter_id).update(
                is_available=True
            )
        audit.record(
            AuditLog.Event.CALL_ENDED,
            ended_by,
            details={
                "request_id": locked.pk,
                "ended_by_id": ended_by.pk if ended_by else None,
            },
        )
        if close_room:
            transaction.on_commit(lambda: end_room(locked))
        # Institution billing, batch 2: the minutes this session used and the interpreter's earning.
        # After the save, and a failure there is only logged: billing never stops a session ending.
        from apps.billing.charging import charge_session_safely

        transaction.on_commit(lambda: charge_session_safely(locked))
    return locked


def push_status(service_request, *, skip_user=None):
    """Push the request's new state to the people it concerns (V2-036).

    ASSIGNED goes to the requester, who is waiting for an interpreter. COMPLETED goes to both people
    on the session except `skip_user`, who just ended it. The words come from status_labels, and
    states with no wording there send nothing.
    """
    message = push_for(service_request.status)
    if message is None:
        return
    title, body = message

    if service_request.status == Status.ASSIGNED:
        people = [service_request.requester]
    elif service_request.status == Status.COMPLETED:
        interpreter = service_request.interpreter
        people = [service_request.requester, interpreter.user if interpreter else None]
    else:
        return

    data = {
        "request_id": service_request.pk,
        "screen": "request-details",
        "status": service_request.status,
    }
    for person in people:
        if person is not None and person != skip_user:
            _notify(person, title, body, data)


def _end_video_session(service_request, now):
    """Mark the call itself ended, if one was ever started, and tell the people in it."""
    from apps.realtime.events import broadcast_video_session_status
    from apps.realtime.models import VideoSession

    video_session = VideoSession.objects.filter(service_request=service_request).first()
    if video_session is None or video_session.status in (
        VideoSession.Status.ENDED,
        VideoSession.Status.FAILED,
    ):
        return  # already over: keep the outcome that was recorded
    video_session.status = VideoSession.Status.ENDED
    video_session.ended_at = video_session.ended_at or now
    video_session.save(update_fields=["status", "ended_at", "updated_at"])
    broadcast_video_session_status(video_session)


OFFER_ACCEPT = "accept"
OFFER_DECLINE = "decline"

_NOT_ACTIVE_MESSAGES = {
    RequestOffer.Outcome.EXPIRED: "This offer has expired.",
    # Withdrawn means another interpreter accepted first, or the requester cancelled.
    RequestOffer.Outcome.WITHDRAWN: "This request is no longer available.",
    RequestOffer.Outcome.ACCEPTED: "You have already accepted this offer.",
    RequestOffer.Outcome.DECLINED: "You have already declined this offer.",
}


def respond_to_offer(offer, action, *, request=None, now=None):
    """An interpreter accepts or declines an offer made to them (V2-010, broadcast in V2-022).

    The request is offered to several interpreters at once, so the first to accept gets it. Accepting
    assigns the request to them, closes every other open offer for it straight away, and switches
    them to unavailable: their other open offers close too, so they are not held by two requests.
    Declining removes only their own offer. The request goes back out to the others only once nobody
    still has an open offer for it.

    Giving the same answer twice returns the offer unchanged, so a retry is safe. Raises OfferNotActive
    when the offer can no longer be answered. ``request`` is the HTTP request, for the audit entry.
    """
    now = now or timezone.now()

    # An offer whose time ran out is expired first, so it cannot be accepted late.
    expire_stale_offers(now=now, service_request=offer.service_request)

    accepting = action == OFFER_ACCEPT
    wanted = (
        RequestOffer.Outcome.ACCEPTED if accepting else RequestOffer.Outcome.DECLINED
    )
    reopened = []

    with transaction.atomic():
        locked = ServiceRequest.objects.select_for_update().get(
            pk=offer.service_request_id
        )
        offer = RequestOffer.objects.select_related("interpreter__user").get(
            pk=offer.pk
        )

        if offer.outcome == wanted:
            return offer

        if locked.status == Status.CANCELLED:
            raise OfferNotActive("This request was cancelled.")

        if offer.outcome != RequestOffer.Outcome.PENDING:
            raise OfferNotActive(_NOT_ACTIVE_MESSAGES[offer.outcome])

        if locked.status != Status.OFFERED:
            raise OfferNotActive("This offer is no longer available.")

        offer.outcome = wanted
        offer.responded_at = now
        offer.save(update_fields=["outcome", "responded_at"])

        if accepting:
            check_transition(locked.status, Status.ASSIGNED)
            locked.status = Status.ASSIGNED
            locked.interpreter = offer.interpreter
            locked.assigned_at = now
            locked.save(
                update_fields=["status", "interpreter", "assigned_at", "updated_at"]
            )

            # Create the actual video-call lifecycle separately from request routing.
            from apps.realtime.events import broadcast_video_session_status
            from apps.realtime.models import VideoSession

            video_session, created = VideoSession.objects.get_or_create(
                service_request=locked,
                defaults={"status": VideoSession.Status.WAITING},
            )

            if created:
                broadcast_video_session_status(video_session)

            broadcast_status(locked)
            push_status(locked)
            # The request is taken: every other interpreter's open offer for it closes now.
            locked.offers.filter(outcome=RequestOffer.Outcome.PENDING).update(
                outcome=RequestOffer.Outcome.WITHDRAWN, responded_at=now
            )

            # The accepting interpreter is busy now, so their open offers for other requests close too.
            busy_with = list(
                RequestOffer.objects.filter(
                    interpreter=offer.interpreter,
                    outcome=RequestOffer.Outcome.PENDING,
                ).values_list("service_request_id", flat=True)
            )

            RequestOffer.objects.filter(
                interpreter=offer.interpreter,
                outcome=RequestOffer.Outcome.PENDING,
            ).update(outcome=RequestOffer.Outcome.WITHDRAWN, responded_at=now)

            InterpreterProfile.objects.filter(pk=offer.interpreter_id).update(
                is_available=False
            )

            for request_id in sorted(set(busy_with)):
                other = ServiceRequest.objects.select_for_update().get(pk=request_id)
                if _reopen_if_unanswered(other, now):
                    reopened.append(other)

        else:
            if _reopen_if_unanswered(locked, now):
                reopened.append(locked)

        audit.record(
            AuditLog.Event.OFFER_ACCEPTED
            if accepting
            else AuditLog.Event.OFFER_DECLINED,
            offer.interpreter.user,
            request,
            target_user=locked.requester,
            details={"request_id": locked.pk, "offer_id": offer.pk},
        )

    # Requests that have no open offers left are offered again straight away, to everyone still eligible.
    for waiting in reopened:
        offer_next(waiting, now=now)

    return offer


def _reopen_if_unanswered(service_request, now):
    """A request still OFFERED with no open offers left goes back to pending, so it can be offered
    again. Returns True when it did. Call it with the request locked."""
    if service_request.status != Status.OFFERED:
        return False
    if service_request.offers.filter(outcome=RequestOffer.Outcome.PENDING).exists():
        return False
    check_transition(service_request.status, Status.PENDING)
    service_request.status = Status.PENDING
    service_request.interpreter = None
    service_request.offered_at = None
    service_request.matched_by_fallback = False
    service_request.save(
        update_fields=[
            "status",
            "interpreter",
            "offered_at",
            "matched_by_fallback",
            "updated_at",
        ]
    )
    broadcast_status(service_request)
    return True


def disconnect_cutoff(now=None):
    return (now or timezone.now()) - settings.REQUESTER_DISCONNECT_GRACE_WINDOW


def _requester_gone(cutoff):
    # A request the app has never checked on counts from when it was made.
    return Q(last_seen_at__lt=cutoff) | Q(
        last_seen_at__isnull=True, created_at__lt=cutoff
    )


def cancel_if_requester_gone(service_request, now=None):
    """Cancel a waiting request whose requester has been silent past the grace window (V2-009 BE-05).

    Safe to call any number of times, and at the same time as other callers: the update only applies
    while the request still qualifies, so it happens once. Returns True when this call cancelled it.
    """
    now = now or timezone.now()
    cancelled = (
        ServiceRequest.objects.filter(
            pk=service_request.pk, status__in=DISCONNECT_CANCELLABLE
        )
        .filter(_requester_gone(disconnect_cutoff(now)))
        .update(
            status=Status.CANCELLED,
            cancelled_at=now,
            cancel_reason=ServiceRequest.CancelReason.REQUESTER_DISCONNECTED,
            updated_at=now,
        )
    )
    if not cancelled:
        return False
    audit.record(
        AuditLog.Event.REQUEST_CANCELLED,
        None,
        target_user=service_request.requester,
        details={
            "request_id": service_request.pk,
            "reason": ServiceRequest.CancelReason.REQUESTER_DISCONNECTED,
        },
    )
    service_request.refresh_from_db()
    broadcast_status(service_request)
    return True


def cancel_disconnected_requests(*, now=None):
    """Cancel every waiting request whose requester has gone quiet. Returns how many."""
    now = now or timezone.now()
    stale = (
        ServiceRequest.objects.filter(status__in=DISCONNECT_CANCELLABLE)
        .filter(_requester_gone(disconnect_cutoff(now)))
        .select_related("requester")
    )
    return sum(
        cancel_if_requester_gone(service_request, now) for service_request in stale
    )


def refresh_for_requester(service_request, *, now=None):
    """What the requester's app gets when it checks on a request: the request is brought up to date
    (using when they were last seen), and only then does this check count as "still here"."""
    now = now or timezone.now()
    refresh_request(service_request, now=now)
    if service_request.status in OPEN_STATUSES:
        ServiceRequest.objects.filter(pk=service_request.pk).update(last_seen_at=now)
        service_request.last_seen_at = now
    return service_request


def expire_stale_offers(*, now=None, service_request=None, interpreter_user=None):
    """Take back offers nobody answered in time. A request goes back to pending once none of its offers
    is still open, and nobody who was offered it is offered it again. Returns how many offers expired."""
    now = now or timezone.now()
    stale = RequestOffer.objects.filter(
        outcome=RequestOffer.Outcome.PENDING,
        expires_at__lte=now,
        service_request__status=ServiceRequest.Status.OFFERED,
    ).select_related("interpreter__user")
    if service_request is not None:
        stale = stale.filter(service_request=service_request)
    if interpreter_user is not None:
        stale = stale.filter(interpreter__user=interpreter_user)

    expired = 0
    for offer in stale:
        with transaction.atomic():
            locked = ServiceRequest.objects.select_for_update().get(
                pk=offer.service_request_id
            )
            # Look again now the row is locked: it may have been answered or cancelled meanwhile.
            still_open = RequestOffer.objects.filter(
                pk=offer.pk, outcome=RequestOffer.Outcome.PENDING
            ).exists()
            if locked.status != ServiceRequest.Status.OFFERED or not still_open:
                continue
            RequestOffer.objects.filter(pk=offer.pk).update(
                outcome=RequestOffer.Outcome.EXPIRED, responded_at=now
            )
            _reopen_if_unanswered(locked, now)
            audit.record(
                AuditLog.Event.OFFER_EXPIRED,
                None,
                target_user=offer.interpreter.user,
                details={"request_id": locked.pk, "offer_id": offer.pk},
            )
            expired += 1
    return expired


def fail_overdue_requests(*, now=None, service_request=None):
    """Mark requests that have waited too long as failed. Returns how many."""
    now = now or timezone.now()
    # Each priority has its own maximum wait: emergencies fail sooner than normal requests (V2-024).
    overdue = ServiceRequest.objects.filter(
        status=ServiceRequest.Status.PENDING
    ).filter(
        Q(
            priority=ServiceRequest.Priority.EMERGENCY,
            created_at__lte=now
            - timedelta(seconds=max_wait_seconds(ServiceRequest.Priority.EMERGENCY)),
        )
        | Q(
            priority=ServiceRequest.Priority.NORMAL,
            created_at__lte=now - timedelta(seconds=max_wait_seconds()),
        )
    )
    if service_request is not None:
        overdue = overdue.filter(pk=service_request.pk)

    failed = 0
    for found in overdue:
        with transaction.atomic():
            locked = ServiceRequest.objects.select_for_update().get(pk=found.pk)
            if locked.status != ServiceRequest.Status.PENDING:
                continue
            locked.status = ServiceRequest.Status.FAILED
            locked.failed_at = now
            locked.failure_reason = "no_interpreter_available"
            locked.save()
            from apps.institutions.alerts import no_interpreter_available

            no_interpreter_available(locked)
            broadcast_status(locked)
            _report_failure(locked)
            failed += 1
    return failed


def _notify(user, title, body, data):
    notification = Notification.objects.create(
        user=user,
        title=title,
        body=body,
        category=Notification.Category.GENERAL,
        data=data,
    )
    # Send the push only after the failure and notification are committed.
    transaction.on_commit(lambda: send_expo_push(notification))
    transaction.on_commit(lambda: send_web_push(notification))


def _report_failure(service_request):
    """Tell the requester nobody could take their request, alert the platform admins when it was an
    emergency, and record it (V2-024)."""
    data = {
        "request_id": service_request.pk,
        "screen": "request-details",
        "priority": service_request.priority,
    }
    title, body = push_for(service_request.status)
    _notify(service_request.requester, title, body, data)

    if service_request.priority == ServiceRequest.Priority.EMERGENCY:
        admins = User.objects.filter(role=User.Role.ADMIN, is_active=True)
        for admin in admins:
            _notify(
                admin,
                "Emergency request not answered",
                f"No interpreter took emergency request #{service_request.pk} in time. Please follow up.",
                data,
            )
    audit.record(
        AuditLog.Event.REQUEST_FAILED,
        None,
        target_user=service_request.requester,
        details={
            "request_id": service_request.pk,
            "reason": service_request.failure_reason,
            "priority": service_request.priority,
        },
    )


def dispatch_pending(*, now=None):
    """Offer every waiting request to an interpreter who is now free. Emergencies go first, then the
    request that has waited longest. Returns how many were offered."""
    waiting = ServiceRequest.objects.filter(
        status=ServiceRequest.Status.PENDING
    ).order_by(
        Case(
            When(priority=ServiceRequest.Priority.EMERGENCY, then=Value(0)),
            default=Value(1),
            output_field=IntegerField(),
        ),
        "created_at",
        "id",
    )
    offered = 0
    for found in waiting:
        if offer_next(found, now=now) is not None:
            offered += 1
    return offered


def refresh_request(service_request, *, now=None):
    """Bring one request up to date: expire its offer if unanswered, give up if it has waited too
    long, and otherwise look for another interpreter. The app polling for status calls this, so the
    queue keeps moving without a background worker. A waiting request whose requester has gone quiet
    is cancelled before it is offered again (V2-009); one that has run out of time fails first."""
    now = now or timezone.now()
    expire_stale_offers(now=now, service_request=service_request)
    service_request.refresh_from_db()
    if service_request.status == ServiceRequest.Status.PENDING:
        fail_overdue_requests(now=now, service_request=service_request)
        service_request.refresh_from_db()
    cancel_if_requester_gone(service_request, now)
    if service_request.status == ServiceRequest.Status.PENDING:
        offer_next(service_request, now=now)
        service_request.refresh_from_db()
    return service_request


def sweep(*, now=None):
    """Move the whole queue forward once. Meant to be run every minute or so, by the
    `dispatch_requests` command or the health check."""
    now = now or timezone.now()
    expired = expire_stale_offers(now=now)
    send_due_offer_reminders()
    # Requests that have waited too long fail first: the person has almost certainly given up, so
    # an interpreter should not be asked to take one.
    failed = fail_overdue_requests(now=now)
    # Then waiting requests whose requester's app has gone quiet are cancelled (V2-009).
    cancel_disconnected_requests(now=now)
    offered = dispatch_pending(now=now)
    # A Deaf user's call whose wallet has run out ends now.
    from apps.billing.charging import end_calls_out_of_money

    wallet_ended = end_calls_out_of_money(now=now)
    return {
        "expired": expired,
        "offered": offered,
        "failed": failed,
        "wallet_ended": wallet_ended,
    }
