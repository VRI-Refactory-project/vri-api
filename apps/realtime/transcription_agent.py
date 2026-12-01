"""LiveKit worker that publishes per-participant live captions for session rooms."""

import asyncio
import logging
import os
import uuid

import django
from django.conf import settings
from livekit import agents, rtc
from livekit.agents import AgentServer
from livekit.agents.stt import SpeechEventType
from livekit.plugins import deepgram

from apps.realtime.transcription import is_active_session_room

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.dev")

logger = logging.getLogger(__name__)
server = AgentServer()


async def _is_active_session_room(room_name):
    django.setup()
    return await asyncio.to_thread(is_active_session_room, room_name)


@server.rtc_session(agent_name="vri-live-captions")
async def transcribe_session(ctx: agents.JobContext):
    room_name = ctx.job.room.name
    if not await _is_active_session_room(room_name):
        logger.info("Ignoring transcription dispatch for an inactive session room")
        ctx.shutdown(reason="inactive session room")
        return

    if not settings.DEEPGRAM_API_KEY:
        logger.error("Transcription worker is missing its STT provider credential")
        ctx.shutdown(reason="transcription provider is not configured")
        return

    await ctx.connect()
    track_tasks = {}
    finished = asyncio.Event()
    empty_room_task = None
    stt_options = {
        "model": settings.LIVEKIT_TRANSCRIPTION_MODEL,
        "api_key": settings.DEEPGRAM_API_KEY,
        "interim_results": True,
    }
    if settings.LIVEKIT_TRANSCRIPTION_LANGUAGE != "multi":
        stt_options["language"] = settings.LIVEKIT_TRANSCRIPTION_LANGUAGE
    else:
        stt_options["language"] = "multi"

    @ctx.room.on("track_subscribed")
    def on_track_subscribed(track, publication, participant):
        if track.kind != rtc.TrackKind.KIND_AUDIO:
            return
        key = (participant.identity, publication.sid)
        if key in track_tasks:
            return
        task = asyncio.create_task(
            _transcribe_track(ctx, track, participant.identity, deepgram.STT(**stt_options))
        )
        track_tasks[key] = task
        task.add_done_callback(
            lambda completed: track_tasks.pop(key, None)
            if track_tasks.get(key) is completed
            else None
        )

    @ctx.room.on("track_unsubscribed")
    def on_track_unsubscribed(track, publication, participant):
        task = track_tasks.pop((participant.identity, publication.sid), None)
        if task:
            task.cancel()

    @ctx.room.on("disconnected")
    def on_disconnected(*_):
        for task in track_tasks.values():
            task.cancel()
        track_tasks.clear()
        ctx.shutdown(reason="session room disconnected")

    async def shutdown_if_room_stays_empty():
        await asyncio.sleep(settings.LIVEKIT_TRANSCRIPTION_EMPTY_ROOM_TIMEOUT_SECONDS)
        if not ctx.room.remote_participants:
            ctx.shutdown(reason="session room stayed empty")

    def on_participant_connected(_participant):
        nonlocal empty_room_task
        if empty_room_task:
            empty_room_task.cancel()
            empty_room_task = None

    def on_participant_disconnected(_participant):
        nonlocal empty_room_task
        if not ctx.room.remote_participants and empty_room_task is None:
            empty_room_task = asyncio.create_task(shutdown_if_room_stays_empty())

    ctx.room.on("participant_connected", on_participant_connected)
    ctx.room.on("participant_disconnected", on_participant_disconnected)

    async def on_shutdown(_reason):
        if empty_room_task:
            empty_room_task.cancel()
        for task in track_tasks.values():
            task.cancel()
        if track_tasks:
            await asyncio.gather(*track_tasks.values(), return_exceptions=True)
        track_tasks.clear()
        finished.set()

    ctx.add_shutdown_callback(on_shutdown)

    # Remote publications present before handler registration can occur during reconnect.
    for participant in ctx.room.remote_participants.values():
        for publication in participant.track_publications.values():
            if publication.track and publication.kind == rtc.TrackKind.KIND_AUDIO:
                on_track_subscribed(publication.track, publication, participant)

    if not ctx.room.remote_participants:
        on_participant_disconnected(None)

    await finished.wait()


async def _transcribe_track(ctx, track, participant_identity, stt):
    """Forward one participant's audio to STT and publish attributed LiveKit segments."""
    audio_stream = rtc.AudioStream(track)
    stt_stream = stt.stream()

    async def publish_results():
        try:
            async for event in stt_stream:
                if event.type not in (
                    SpeechEventType.INTERIM_TRANSCRIPT,
                    SpeechEventType.FINAL_TRANSCRIPT,
                ) or not event.alternatives:
                    continue
                alternative = event.alternatives[0]
                await ctx.room.local_participant.publish_transcription(
                    rtc.Transcription(
                        participant_identity=participant_identity,
                        track_sid=track.sid,
                        segments=[
                            rtc.TranscriptionSegment(
                                id=event.request_id or str(uuid.uuid4()),
                                text=alternative.text,
                                language=alternative.language or settings.LIVEKIT_TRANSCRIPTION_LANGUAGE,
                                start_time=int(alternative.start_time or 0),
                                end_time=int(alternative.end_time or 0),
                                final=event.type == SpeechEventType.FINAL_TRANSCRIPT,
                            )
                        ],
                    )
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            # Provider errors are logged without speech or transcript payloads.
            logger.exception("Transcription stream failed for a participant audio track")
        finally:
            await stt_stream.aclose()

    try:
        result_task = asyncio.create_task(publish_results())
        async for audio_event in audio_stream:
            stt_stream.push_frame(audio_event.frame)
        stt_stream.end_input()
        await result_task
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Could not process a participant audio track for captions")
    finally:
        await audio_stream.aclose()
        await stt_stream.aclose()


if __name__ == "__main__":
    agents.cli.run_app(server)
