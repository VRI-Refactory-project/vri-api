# Live call captions

Live captions run in a separate LiveKit Agents worker. The API embeds a room-scoped agent dispatch in the existing participant access token. LiveKit dispatches the worker only when that unique `session-<request id>` room is created, so user and guest tokens keep their current room authorization and the worker starts once per room.

The worker checks that the room maps to an accepted, non-ended `VideoSession` before joining. It subscribes to each participant audio track separately and sends each resulting segment through LiveKit's standard transcription publishing API. The segment's participant identity is the source audio publisher, which lets the client associate captions with the participant name. Transcript text is never written to backend logs or stored by this service.

## Configuration

Set these variables in the backend and worker environments:

| Variable | Description |
| --- | --- |
| `LIVEKIT_TRANSCRIPTION_ENABLED` | Set to `true` to attach the worker dispatch to call and guest tokens. Defaults to `false`. |
| `DEEPGRAM_API_KEY` | API key for the Deepgram streaming STT provider. |
| `LIVEKIT_TRANSCRIPTION_MODEL` | Deepgram model; defaults to `nova-3`. |
| `LIVEKIT_TRANSCRIPTION_LANGUAGE` | Language code or `multi` for automatic supported-language detection; defaults to `multi`. |
| `LIVEKIT_TRANSCRIPTION_EMPTY_ROOM_TIMEOUT_SECONDS` | How long the worker waits for a participant to return before leaving an empty room; defaults to 300 seconds. |

The worker also needs the existing `LIVEKIT_URL`, `LIVEKIT_API_KEY`, and `LIVEKIT_API_SECRET`. The API and worker must use the same LiveKit project credentials. Keep the API key and provider key in the deployment secret store and do not commit them.

For Docker Compose, enable the settings in `.env` and start the optional worker profile:

```sh
docker compose --profile transcription up --build
```

Deploy `python -m apps.realtime.transcription_agent start` as a long-running worker alongside the API in other environments. Both services must reach the same LiveKit server. The worker's agent name is `vri-live-captions` and must match the name embedded by the API.

When enabled, configure the LiveKit webhook at `/api/v1/realtime/livekit/webhook/` as already required for call lifecycle updates. End-session cleanup deletes the whole session room, which disconnects the worker and closes all audio and STT streams. The LiveKit Agents worker manages connection retries; on reconnection, newly subscribed participant tracks are processed as fresh audio streams. When the last participant leaves, the worker waits up to the empty-room timeout for a reconnect, then exits so LiveKit can emit the normal room-finished lifecycle event.

The frontend continues to receive `RoomEvent.TranscriptionReceived`; no transcript database or custom data-message channel is used.
