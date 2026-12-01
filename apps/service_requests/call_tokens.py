import asyncio
import json
import logging
from datetime import timedelta

from django.conf import settings
from livekit import api

logger = logging.getLogger(__name__)
TRANSCRIPTION_AGENT_NAME = "vri-live-captions"


def _with_transcription_dispatch(token):
    """Dispatch the captions worker when this token creates the session room."""
    if settings.LIVEKIT_TRANSCRIPTION_ENABLED:
        token.with_room_config(
            api.RoomConfiguration(
                agents=[api.RoomAgentDispatch(agent_name=TRANSCRIPTION_AGENT_NAME)]
            )
        )
    return token


def room_name(service_request):
    return f"session-{service_request.pk}"


# The platform role of an account, as the call screen names it under the person's name.
_CALL_ROLES = {
    "deaf_hoh": "deaf",
    "interpreter": "interpreter",
    "institution": "institution",
    "admin": "admin",
}


def _role_metadata(role):
    """What the call screen reads to show a tag under someone's name. It is signed into the token,
    so a person can rename themselves but cannot give themselves another role."""
    return json.dumps({"role": role})


def create_call_token(service_request, user):
    """A LiveKit token that lets this user join this session's room and nothing else."""
    grants = api.VideoGrants(
        room_join=True,
        room=room_name(service_request),
        can_publish=True,
        can_subscribe=True,
        can_publish_data=True,
        can_update_own_metadata=True,  # lets people rename themselves in the call
    )
    token = (
        api.AccessToken(settings.LIVEKIT_API_KEY, settings.LIVEKIT_API_SECRET)
        .with_identity(f"user-{user.pk}")
        .with_name(user.full_name)
        .with_metadata(_role_metadata(_CALL_ROLES.get(user.role, "participant")))
        .with_ttl(timedelta(minutes=10))
        .with_grants(grants)
    )
    return _with_transcription_dispatch(token).to_jwt()


def create_guest_token(service_request, invitation):
    """Same room as the interpreter and Deaf user, but the identity is a guest, not a user."""
    grants = api.VideoGrants(
        room_join=True,
        room=room_name(service_request),  # only this session's room
        can_publish=True,  # the guest app decides: video, or audio only
        can_subscribe=True,
        can_publish_data=True,
        can_update_own_metadata=True,  # lets the guest rename themselves in the call
    )
    token = (
        api.AccessToken(settings.LIVEKIT_API_KEY, settings.LIVEKIT_API_SECRET)
        .with_identity(f"guest-{invitation.pk}")
        .with_name("Hearing guest")
        .with_metadata(_role_metadata("guest"))
        .with_ttl(timedelta(minutes=10))
        .with_grants(grants)
    )
    return _with_transcription_dispatch(token).to_jwt()


async def _identities_in_room(room):
    # LiveKit's server API is async, so we wrap it below to call it from normal Django views.
    async with api.LiveKitAPI(
        settings.LIVEKIT_URL, settings.LIVEKIT_API_KEY, settings.LIVEKIT_API_SECRET
    ) as lkapi:
        result = await lkapi.room.list_participants(
            api.ListParticipantsRequest(room=room)
        )
        return [p.identity for p in result.participants]


def interpreter_is_in_room(service_request):
    """True when the assigned interpreter is connected to the call right now."""
    if service_request.interpreter is None:
        return False
    wanted = f"user-{service_request.interpreter.user_id}"  # same identity create_call_token uses
    try:
        return wanted in asyncio.run(_identities_in_room(room_name(service_request)))
    except Exception:
        return False  # if LiveKit cannot be reached, the guest simply keeps waiting


async def _remove(room, identity):
    async with api.LiveKitAPI(
        settings.LIVEKIT_URL, settings.LIVEKIT_API_KEY, settings.LIVEKIT_API_SECRET
    ) as lkapi:
        await lkapi.room.remove_participant(
            api.RoomParticipantIdentity(room=room, identity=identity)
        )


async def _delete_room(room):
    async with api.LiveKitAPI(
        settings.LIVEKIT_URL, settings.LIVEKIT_API_KEY, settings.LIVEKIT_API_SECRET
    ) as lkapi:
        await lkapi.room.delete_room(api.DeleteRoomRequest(room=room))


def end_room(service_request):
    """Close the live call for everyone in it. If LiveKit cannot be reached or the room is
    already gone, nothing happens: the session is already ended in our own records."""
    try:
        asyncio.run(_delete_room(room_name(service_request)))
    except Exception:
        logger.warning(
            "Could not close the LiveKit room for request %s",
            service_request.pk,
            exc_info=True,
        )


def remove_guest_from_room(service_request, invitation):
    """Kick the guest out of the live call. If they are not in it, nothing happens."""
    try:
        asyncio.run(_remove(room_name(service_request), f"guest-{invitation.pk}"))
    except Exception:
        pass
