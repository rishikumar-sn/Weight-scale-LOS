#!/usr/bin/env python3
"""Optional real-SFU smoke test with synthetic SDK tracks, without endpoint hardware."""
import asyncio
import os
import sys
from pathlib import Path
from uuid import uuid4

from livekit import rtc

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from los import call_media


async def exercise(mode):
    call_id = uuid4()
    call = {"id": call_id, "station_id": "synthetic", "accepted_user_id": 1, "media_mode": mode,
            "livekit_room_name": f"embsys-call-{call_id}"}
    endpoint = os.getenv("LIVEKIT_TEST_RTC_URL") or call_media.endpoint()[0]
    rooms = {}
    try:
        await call_media.request("create", call)
        roles = call_media.roles(call)
        camera_role = "station_camera" if mode == "backend_camera" else "station_ui"
        ready = {}
        for role, (identity, sources) in roles.items():
            room = rtc.Room()
            rooms[role] = room
            subscriptions = set()
            room.on("track_subscribed", lambda track, publication, participant, out=subscriptions: out.add(
                (participant.identity, publication.source)))
            grant = call_media.join_token(call, role)
            await room.connect(endpoint, grant["token"], rtc.RoomOptions(auto_subscribe=role != "station_camera"))
            ready[role] = subscriptions
            capture = rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
            if "microphone" in sources:
                stream = rtc.AudioSource(48000, 1)
                mic = rtc.LocalAudioTrack.create_audio_track("synthetic audio", stream)
                await room.local_participant.publish_track(mic, capture)
            if "camera" in sources:
                stream = rtc.VideoSource(320, 180)
                video = rtc.LocalVideoTrack.create_video_track("synthetic video", stream)
                await room.local_participant.publish_track(video, rtc.TrackPublishOptions(
                    source=rtc.TrackSource.SOURCE_CAMERA,
                ))
        video_frame = rtc.VideoFrame(320, 180, rtc.VideoBufferType.RGBA, bytes(320 * 180 * 4))
        reports = {
            role: {"connection_state": "connected", "audio_ready": False, "video_ready": False} for role in roles
        }
        for _ in range(60):
            stream.capture_frame(video_frame)
            await asyncio.sleep(.1)
            reports["los_ui"]["audio_ready"] = (roles["station_ui"][0], rtc.TrackSource.SOURCE_MICROPHONE) in ready["los_ui"]
            reports["los_ui"]["video_ready"] = (roles[camera_role][0], rtc.TrackSource.SOURCE_CAMERA) in ready["los_ui"]
            reports["station_ui"]["audio_ready"] = (roles["los_ui"][0], rtc.TrackSource.SOURCE_MICROPHONE) in ready["station_ui"]
            reports[camera_role]["video_ready"] = True
            participants = await call_media.request("inspect", call)
            if participants and call_media.ready(call, participants, reports):
                break
        else:
            raise AssertionError(f"Expected tracks and subscriptions were not present for {mode}")
        await call_media.request("delete", call)
        assert not await call_media.request("inspect", call)
        print(f"LiveKit verified {mode} participant grants, synthetic subscriptions and room teardown.")
    finally:
        await asyncio.gather(*(room.disconnect() for room in rooms.values()), return_exceptions=True)
        await call_media.request("delete", call)


async def main():
    await call_media.request("probe")
    for mode in ("backend_camera", "browser_camera"):
        await exercise(mode)


if __name__ == "__main__":
    asyncio.run(main())
