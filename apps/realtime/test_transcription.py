"""Authorization and token dispatch tests for live transcription."""

import jwt
from django.test import TestCase, override_settings

from apps.realtime.models import VideoSession
from apps.realtime.transcription import is_active_session_room
from apps.service_requests.call_tokens import create_call_token, create_guest_token
from apps.service_requests.models import ServiceRequest, SessionInvitation
from apps.service_requests.services import create_request, respond_to_offer
from apps.service_requests.test_offers import make_interpreter, make_user

TEST_SECRET = "test-secret-that-is-at-least-32-characters"


@override_settings(
    LIVEKIT_API_KEY="testkey",
    LIVEKIT_API_SECRET=TEST_SECRET,
)
class LiveTranscriptionTests(TestCase):
    def setUp(self):
        make_interpreter()
        self.requester = make_user("deaf_hoh")
        self.request, _ = create_request(requester=self.requester)
        respond_to_offer(self.request.offers.get(), "accept")
        self.video_session = VideoSession.objects.get(service_request=self.request)

    @override_settings(LIVEKIT_TRANSCRIPTION_ENABLED=True)
    def test_call_token_dispatch_is_bound_to_its_session_room(self):
        claims = jwt.decode(
            create_call_token(self.request, self.requester),
            TEST_SECRET,
            algorithms=["HS256"],
        )
        self.assertEqual(
            claims["roomConfig"]["agents"],
            [{"agentName": "vri-live-captions"}],
        )
        self.assertEqual(claims["video"]["room"], f"session-{self.request.pk}")

    @override_settings(LIVEKIT_TRANSCRIPTION_ENABLED=True)
    def test_guest_token_dispatch_is_bound_to_its_session_room(self):
        invitation = SessionInvitation.objects.create(
            service_request=self.request,
            email="guest@example.com",
        )
        claims = jwt.decode(
            create_guest_token(self.request, invitation),
            TEST_SECRET,
            algorithms=["HS256"],
        )
        self.assertEqual(
            claims["roomConfig"]["agents"][0]["agentName"], "vri-live-captions"
        )

    @override_settings(LIVEKIT_TRANSCRIPTION_ENABLED=False)
    def test_dispatch_is_omitted_when_captions_are_disabled(self):
        claims = jwt.decode(
            create_call_token(self.request, self.requester),
            TEST_SECRET,
            algorithms=["HS256"],
        )
        self.assertNotIn("roomConfig", claims)

    def test_only_active_accepted_session_room_is_authorized(self):
        self.assertTrue(is_active_session_room(f"session-{self.request.pk}"))
        self.assertFalse(is_active_session_room("session-0"))
        self.assertFalse(is_active_session_room(f"other-{self.request.pk}"))
        self.assertFalse(is_active_session_room(f"session-{self.request.pk}-extra"))

    def test_ended_session_room_is_not_authorized(self):
        self.video_session.status = VideoSession.Status.ENDED
        self.video_session.save(update_fields=["status"])
        self.assertFalse(is_active_session_room(f"session-{self.request.pk}"))

    def test_unaccepted_request_room_is_not_authorized(self):
        self.request.status = ServiceRequest.Status.CANCELLED
        self.request.save(update_fields=["status"])
        self.assertFalse(is_active_session_room(f"session-{self.request.pk}"))
