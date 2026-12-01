"""Authorization and room-boundary checks for live captions."""


def is_active_session_room(room_name):
    """Return true only for a running session room backed by an accepted request."""
    from apps.realtime.models import VideoSession
    from apps.service_requests.models import ServiceRequest

    prefix, separator, request_id = room_name.partition("-")
    if prefix != "session" or not separator or not request_id.isdecimal():
        return False
    return VideoSession.objects.filter(
        service_request_id=int(request_id),
        status__in=(
            VideoSession.Status.WAITING,
            VideoSession.Status.CONNECTING,
            VideoSession.Status.CONNECTED,
        ),
        service_request__status=ServiceRequest.Status.ASSIGNED,
        service_request__ended_at__isnull=True,
    ).exists()
