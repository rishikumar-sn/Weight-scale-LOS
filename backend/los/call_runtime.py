"""Durable deadlines and shared WebSocket delivery from PostgreSQL."""
import asyncio
import logging
from time import monotonic
from contextlib import asynccontextmanager
from datetime import UTC, timedelta
from urllib.parse import urlsplit
from uuid import uuid4

import psycopg
from fastapi import HTTPException, WebSocket, WebSocketDisconnect
from fastapi.encoders import jsonable_encoder
from starlette.concurrency import run_in_threadpool

from . import audit_state, call_media, calls
from .call_state import MEDIA, TERMINAL, enabled, now, release_if_safe, scope, seconds, snapshot, transition
from .db import connect

log = logging.getLogger(__name__)


def reconcile(call_id):
    with connect() as conn:
        call = conn.execute("""
            SELECT * FROM video_call_sessions WHERE id = %s FOR UPDATE SKIP LOCKED
        """, (call_id,)).fetchone()
        if not call:
            return
        status = call["status"]
        if status == "RINGING":
            if not enabled():
                transition(conn, call, "CANCELLED", reason="feature_disabled")
            elif call["expires_at"] <= now():
                transition(conn, call, "MISSED", reason="ring_timeout")
            return
        if status in MEDIA:
            audit_state.expire_actions(conn, call)
            if not enabled():
                transition(conn, call, "ENDING", reason="feature_disabled")
            elif call["deadline_at"] and call["deadline_at"] <= now():
                expire_media(conn, call)
            else:
                reconcile_media(conn, call)
            return
        if status == "ENDING":
            reason = call["end_reason"]
            terminal = {
                "user_ended": "COMPLETED", "user_ended_before_connect": "CANCELLED",
                "feature_disabled": "CANCELLED",
            }.get(reason, "FAILED")
            call = transition(conn, call, terminal, reason=reason)
            # Commit the terminal state before making the external teardown request.
            conn.commit()
            return
        if status in TERMINAL and call["room_requested"] and not call["room_closed_at"]:
            if not call["room_deleted_at"] or not call["token_until"] or call["token_until"] + timedelta(seconds=5) <= now():
                try:
                    call_media.run("delete", call)
                except call_media.MediaUnavailable:
                    return
                call = conn.execute("""
                    UPDATE video_call_sessions SET room_deleted_at = coalesce(room_deleted_at, clock_timestamp()),
                        room_closed_at = CASE WHEN token_until IS NULL OR
                        token_until + interval '5 seconds' <= clock_timestamp() THEN clock_timestamp() END
                    WHERE id = %s RETURNING *
                """, (call_id,)).fetchone()
                release_if_safe(conn, call)


def expire_media(conn, call):
    reason = "connect_timeout" if call["status"] == "CONNECTING" else "reconnect_timeout"
    transition(conn, call, "ENDING", reason=reason)


def reconcile_media(conn, call):
    call_id = call["id"]
    try:
        if not call["room_ready_at"]:
            call_media.run("create", call)
            conn.execute("""
                UPDATE video_call_sessions SET room_ready_at = clock_timestamp() WHERE id = %s
            """, (call_id,))
            return
        participants = call_media.run("inspect", call)
    except call_media.MediaUnavailable:
        participants = []
    if participants is None:
        conn.execute("UPDATE video_call_sessions SET room_ready_at = NULL WHERE id = %s", (call_id,))
        conn.execute("DELETE FROM video_call_media_status WHERE call_id = %s", (call_id,))
    rows = conn.execute("""
        SELECT * FROM video_call_media_status WHERE call_id = %s
            AND confirmed_at > clock_timestamp() - make_interval(secs => %s)
    """, (call_id, seconds("STALE", 30))).fetchall()
    reports = {row["role"]: row for row in rows}
    ready = bool(participants) and call["local_ready_at"] and call_media.ready(call, participants, reports)
    if call["deadline_at"] and call["deadline_at"] <= now():
        expire_media(conn, call)
    elif ready and call["status"] != "ACTIVE":
        transition(conn, call, "ACTIVE")
    elif not ready and call["status"] == "ACTIVE":
        transition(conn, call, "RECONNECTING")


def due_calls():
    with connect() as conn:
        return [row["id"] for row in conn.execute("""
            SELECT id FROM video_call_sessions
            WHERE (status = 'RINGING' AND (expires_at <= clock_timestamp() OR NOT %s))
                OR status IN ('CONNECTING','ACTIVE','RECONNECTING','ENDING')
                OR (ended_at IS NOT NULL AND room_requested AND room_closed_at IS NULL
                    AND (room_deleted_at IS NULL OR token_until IS NULL
                        OR token_until + interval '5 seconds' <= clock_timestamp()))
            ORDER BY coalesce(deadline_at, expires_at), id
        """, (enabled(),)).fetchall()]


async def worker(stop):
    semaphore = asyncio.Semaphore(8)

    async def process(call_id):
        async with semaphore:
            if stop.is_set():
                return
            try:
                await run_in_threadpool(reconcile, call_id)
            except Exception as exc:
                log.error("Call reconciliation failed for %s (%s)", call_id, type(exc).__name__)

    while not stop.is_set():
        try:
            await asyncio.gather(*(process(call_id) for call_id in await run_in_threadpool(due_calls)))
        except psycopg.Error as exc:
            log.error("Call reconciliation database unavailable (%s)", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=1)
        except TimeoutError:
            pass


@asynccontextmanager
async def lifespan(app):
    stop = asyncio.Event()
    task = asyncio.create_task(worker(stop))
    try:
        yield
    finally:
        stop.set()
        await task


def websocket_origin_allowed(socket):
    raw = socket.headers.get("origin")
    if not raw:
        return True
    scheme = {"ws": "http", "wss": "https"}[socket.url.scheme]
    origin = urlsplit(raw)
    return (origin.scheme, origin.netloc) == (scheme, socket.headers.get("host"))


def envelope(event_type, call=None, row=None):
    return {
        "event_id": f"call-{row['event_id']}:{event_type}" if row else str(uuid4()),
        "type": event_type,
        "call_id": call["call_id"] if call else None,
        "state_version": row["event_version"] if row else None,
        "timestamp": row["event_time"].astimezone(UTC) if row else now(),
        "payload": {"call": call} if call else {},
    }


def read_feed(socket, cursor, fingerprints):
    with connect() as conn:
        actor = calls.authenticate(socket, conn)
        upper = conn.execute("SELECT coalesce(max(event_id), 0) AS cursor FROM video_call_events").fetchone()["cursor"]
        if cursor is None:
            return upper, fingerprints, []
        where, params = scope(actor)
        if actor["kind"] == "station":
            audience, audience_params = "true", ()
        else:
            audience = """
                ((c.initiator_type = 'los_user' AND c.initiator_id = %s) OR c.accepted_user_id = %s OR EXISTS (
                    SELECT 1 FROM video_call_notifications n WHERE n.call_id = c.id
                        AND n.recipient_user_id = %s AND n.notification_type = 'incoming' AND n.dismissed_at IS NULL
                ))
            """
            audience_params = (str(actor["id"]), actor["id"], actor["id"])
        rows = conn.execute(f"""
            SELECT c.*, e.event_id, e.event_type, e.state_version AS event_version,
                e.timestamp AS event_time, e.metadata
            FROM video_call_events e JOIN video_call_sessions c ON c.id = e.call_id
            WHERE e.event_id > %s AND e.event_id <= %s AND {where} AND {audience}
            ORDER BY e.event_id LIMIT 100
        """, (cursor, upper, *params, *audience_params)).fetchall()
        messages = []
        for row in rows:
            kind = row["event_type"]
            if kind.startswith(("audit.", "call.message.")):
                if not audit_state.enabled() or not calls.participant(actor, row):
                    continue
                if actor["kind"] == "station" and not (
                    kind.startswith("call.message.") or (kind.startswith("audit.action.")
                        and row["metadata"].get("action_type") in audit_state.MACHINE_ACTIONS)
                ):
                    continue
                message = envelope(kind, {"call_id": row["id"]}, row)
                message["payload"] = row["metadata"]
                messages.append(message)
                continue
            if kind == "notification.updated" and row["metadata"].get("recipient") != actor["id"]:
                continue
            call = snapshot(conn, actor, row)
            if kind == "call.ringing" and not call["outgoing"]:
                kind = "call.incoming"
            if kind == "call.connecting":
                if actor["kind"] == "los_user" and actor["id"] != row["accepted_user_id"]:
                    messages.append(envelope("call.answered_elsewhere", call, row))
                    continue
                messages.append(envelope("call.accepted", call, row))
            messages.append(envelope(kind, call, row))
        cursor = rows[-1]["event_id"] if len(rows) == 100 else upper
        if actor["kind"] == "los_user" and enabled():
            machines = tuple((m["station_id"], m["online"], m["operation_state"], m["callable"])
                             for m in calls.directory(conn, actor))
            notification = conn.execute("""
                SELECT count(*) AS total, max(greatest(read_at, dismissed_at, created_at)) AS version
                FROM video_call_notifications WHERE recipient_user_id = %s
            """, (actor["id"],)).fetchone()
            new = (machines, notification)
            if not fingerprints or fingerprints[0] != machines:
                messages.append(envelope("machine.availability_changed"))
            if not fingerprints or fingerprints[1] != notification:
                messages.append(envelope("notification.updated"))
            fingerprints = new
        return cursor, fingerprints, messages


def weight_feed(socket, previous):
    if socket.headers.get("X-Station-ID"):
        return None, None
    with connect() as conn:
        actor = calls.authenticate(socket, conn)
        if actor["kind"] != "los_user":
            return None, None
        clause, params = scope(actor)
        call = conn.execute(f"""
            SELECT c.id, c.status FROM video_call_sessions c JOIN stations s ON s.id = c.station_id
            WHERE c.accepted_user_id = %s AND c.status IN ('ACTIVE','RECONNECTING')
                AND s.remote_audit_version = 1 AND {clause}
        """, (actor["id"], *params)).fetchone()
        if not call:
            return None, None
        data = audit_state.latest(conn, call)
        reading = data["reading"]
        fingerprint = (str(call["id"]), data["status"], reading["reading_id"] if reading else None,
                       data.get("last_received_at"))
        if fingerprint == previous:
            return previous, None
        return fingerprint, {
            "event_id": "weight:" + ":".join(str(value) for value in fingerprint),
            "type": "call.weight.updated", "call_id": call["id"], "state_version": None,
            "timestamp": data["server_time"], "payload": data,
        }


@calls.router.websocket("/events")
async def events(socket: WebSocket):
    if not websocket_origin_allowed(socket):
        await socket.close(code=1008)
        return
    try:
        cursor, fingerprints, _ = await run_in_threadpool(read_feed, socket, None, None)
        await socket.accept()
        await socket.send_json(jsonable_encoder(envelope("connection.ready")))
        next_events = 0
        weight_fingerprint = None
        while True:
            if monotonic() >= next_events:
                cursor, fingerprints, messages = await run_in_threadpool(read_feed, socket, cursor, fingerprints)
                for message in messages:
                    await socket.send_json(jsonable_encoder(message))
                next_events = monotonic() + 2
            if audit_state.enabled():
                weight_fingerprint, weight = await run_in_threadpool(weight_feed, socket, weight_fingerprint)
                if weight:
                    await socket.send_json(jsonable_encoder(weight))
            try:
                frame = await asyncio.wait_for(socket.receive(), timeout=1 / audit_state.rate() if audit_state.enabled() else 2)
                if frame["type"] == "websocket.disconnect":
                    break
                # The application event socket is server-to-client only.
                await socket.close(code=1008)
                break
            except TimeoutError:
                pass
    except HTTPException:
        await socket.close(code=1008)
    except psycopg.Error:
        await socket.close(code=1013)
    except (WebSocketDisconnect, OSError):
        pass
