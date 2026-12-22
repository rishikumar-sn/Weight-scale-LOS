"""Self-hosted LiveKit administration and narrowly scoped participant grants."""
import asyncio
import os
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from aiohttp import ClientTimeout
from livekit import api

JOIN_TTL = timedelta(seconds=45)


def endpoint():
    value = os.getenv("LIVEKIT_URL", "")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return "", ""
    if (parsed.scheme == "wss" and parsed.hostname and port != 0 and not parsed.username
            and not parsed.password and not parsed.query and not parsed.fragment
            and all(character.isalnum() or character in ".:-[]" for character in parsed.netloc)):
        return value, f"wss://{parsed.netloc} https://{parsed.netloc}"
    return "", ""


def credentials():
    url = os.getenv("LIVEKIT_API_URL", "")
    key = os.getenv("LIVEKIT_API_KEY", "")
    secret = os.getenv("LIVEKIT_API_SECRET", "")
    try:
        api_endpoint = urlsplit(url)
    except ValueError:
        raise MediaUnavailable("LiveKit configuration is invalid.") from None
    if not (endpoint()[0] and api_endpoint.scheme in ("http", "https") and api_endpoint.hostname
            and not api_endpoint.username and key and len(secret) >= 32):
        raise MediaUnavailable("LiveKit configuration is missing.")
    return url, key, secret


class MediaUnavailable(Exception):
    pass


def roles(call):
    station = f"station:{call['station_id']}"
    result = {
        "los_ui": (f"los:{call['accepted_user_id']}", ["microphone"]),
        "station_ui": (f"{station}:ui", ["microphone"]),
    }
    if call["media_mode"] == "backend_camera":
        result["station_camera"] = (f"{station}:camera", ["camera"])
    else:
        result["station_ui"][1].append("camera")
    return result


def join_token(call, role):
    _, key, secret = credentials()
    identity, sources = roles(call)[role]
    grants = api.VideoGrants(
        room_join=True, room=call["livekit_room_name"],
        can_publish=True, can_publish_sources=sources, can_subscribe=role != "station_camera",
        can_publish_data=False, can_update_own_metadata=False,
    )
    now = datetime.now(UTC)
    token = (api.AccessToken(key, secret).with_identity(identity)
             .with_grants(grants).with_ttl(JOIN_TTL).to_jwt())
    return {"call_id": call["id"], "url": endpoint()[0], "room_name": call["livekit_room_name"],
            "participant_identity": identity, "token": token, "expires_at": now + JOIN_TTL}


async def request(action, call=None):
    url, key, secret = credentials()
    try:
        async with api.LiveKitAPI(url, key, secret, timeout=ClientTimeout(total=2)) as client:
            if action == "probe":
                await client.room.list_rooms(api.ListRoomsRequest(names=["embsys-healthcheck"]))
                return
            name = call["livekit_room_name"]
            if action == "create":
                await client.room.create_room(api.CreateRoomRequest(
                    name=name, max_participants=len(roles(call)), empty_timeout=60, departure_timeout=45,
                ))
                return
            if action == "delete":
                await client.room.delete_room(api.DeleteRoomRequest(room=name))
                return
            allowed = {identity for identity, _ in roles(call).values()}
            participants = await client.room.list_participants(api.ListParticipantsRequest(room=name))
            for participant in participants.participants:
                if participant.identity not in allowed:
                    await client.room.remove_participant(api.RoomParticipantIdentity(
                        room=name, identity=participant.identity,
                    ))
            return participants.participants
    except api.TwirpError as exc:
        if exc.code == "not_found" and action == "delete":
            return
        if exc.code == "not_found" and action == "inspect":
            return None
        raise MediaUnavailable("LiveKit is unavailable.") from None
    except (OSError, TimeoutError, ValueError):
        raise MediaUnavailable("LiveKit is unavailable.") from None


def run(action, call=None):
    return asyncio.run(request(action, call))


def ready(call, participants, reports):
    expected = roles(call)
    if set(reports) != set(expected):
        return False
    participants = {participant.identity: participant for participant in participants}
    source_codes = {"camera": api.TrackSource.CAMERA, "microphone": api.TrackSource.MICROPHONE}
    for role, (identity, sources) in expected.items():
        participant = participants.get(identity)
        if participant is None or participant.state != api.ParticipantInfo.ACTIVE:
            return False
        actual = [track.source for track in participant.tracks]
        if sorted(actual) != sorted(source_codes[source] for source in sources):
            return False
        report = reports[role]
        if report["connection_state"] != "connected":
            return False
        if role != "station_camera" and not report["audio_ready"]:
            return False
        if (role == "los_ui" or "camera" in sources) and not report["video_ready"]:
            return False
    tracks_by_role = {
        role: {track.source: track.sid for track in participants[identity].tracks}
        for role, (identity, _) in expected.items()
    }
    camera_role = "station_camera" if "station_camera" in expected else "station_ui"
    subscriptions = (
        ("los_ui", "audio_track_sid", "station_ui", api.TrackSource.MICROPHONE),
        ("station_ui", "audio_track_sid", "los_ui", api.TrackSource.MICROPHONE),
        ("los_ui", "video_track_sid", camera_role, api.TrackSource.CAMERA),
        (camera_role, "video_track_sid", camera_role, api.TrackSource.CAMERA),
    )
    return all(
        not reports[subscriber].get(field) or reports[subscriber][field] == tracks_by_role[publisher][source]
        for subscriber, field, publisher, source in subscriptions
    )
