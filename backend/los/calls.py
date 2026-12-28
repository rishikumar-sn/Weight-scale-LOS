"""Authenticated EMBSYS call and machine integration endpoints."""
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from . import auth, call_media
from .call_state import (
    LIVE, MEDIA, TERMINAL, enabled, event, invite, load, notify, now, owns, participant,
    problem, release_if_safe, scope, seconds, snapshot, transition, utc_fields,
)
from .db import database
from .machine_operations import lock_station, reservation

router = APIRouter(prefix="/calls", tags=["Live calling"])
Role = Literal["los_ui", "station_ui", "station_camera"]
Mode = Literal["backend_camera", "browser_camera"]


def authenticate(request, conn):
    try:
        if request.headers.get("X-Station-ID"):
            row = auth.station(request, conn)
            return {**row, "kind": "station"}
        row = auth.staff(request, conn)
        return {**row, "kind": "los_user"}
    except auth.HTTPException as exc:
        problem(exc.status_code, "authentication_required", str(exc.detail))


def principal(request: Request, conn=Depends(database)):
    return authenticate(request, conn)


def require_enabled():
    if not enabled():
        problem(503, "calls_disabled", "Live calling is disabled.")


def require_station(actor):
    if actor["kind"] != "station":
        problem(403, "station_required", "Registered machine credentials are required.")


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Create(Payload):
    target_type: Literal["station", "branch_admin", "super_admin"]
    station_id: str | None = Field(default=None, max_length=80)
    client_request_id: UUID


class Mutation(Payload):
    expected_version: int = Field(ge=1)
    client_request_id: UUID
    reason: Literal["user_ended", "user_cancelled", "declined", "local_busy", "device_failure"] | None = None


class MediaRole(Payload):
    participant_role: Role


class MediaStatus(MediaRole):
    connection_state: Literal["connecting", "connected", "reconnecting", "disconnected", "failed"]
    video_ready: bool = False
    audio_ready: bool = False
    audio_track_sid: str | None = Field(default=None, max_length=80)
    video_track_sid: str | None = Field(default=None, max_length=80)


class Capability(Payload):
    media_mode: Mode
    local_idle: bool
    remote_audit_version: Literal[1] | None = None


class LocalConfirmation(Payload):
    reservation_generation: UUID
    local_idle: Literal[True]


def lock_request(conn, actor, request_id, action, signature):
    actor_id = str(actor["id"])
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 14001))",
                 (f"calls:{actor['kind']}:{actor_id}",))
    existing = conn.execute("""
        SELECT * FROM video_call_requests WHERE actor_type = %s AND actor_id = %s AND request_id = %s
    """, (actor["kind"], actor_id, request_id)).fetchone()
    if existing:
        if existing["action"] != action or existing["signature"] != signature:
            problem(409, "idempotency_conflict", "This request ID already belongs to a different action.")
        return load(conn, actor, existing["call_id"])
    return None


def remember(conn, actor, request_id, action, signature, call):
    conn.execute("INSERT INTO video_call_requests VALUES (%s,%s,%s,%s,%s,%s)",
                 (actor["kind"], str(actor["id"]), request_id, action, signature, call["id"]))


def directory(conn, actor):
    clause, params = scope(actor, "entry")
    rows = conn.execute(f"""
        WITH entry AS (
            SELECT s.id AS station_id, s.branch_code AS branch_id, s.name AS machine_name,
                b.name AS branch_name, greatest(s.last_seen_at, s.call_seen_at) AS last_seen_at,
                s.enabled AND coalesce(greatest(s.last_seen_at, s.call_seen_at) >
                    clock_timestamp() - make_interval(secs => %s), false) AS online,
                coalesce(r.status, 'AVAILABLE') AS operation_state,
                s.call_media_mode AS media_mode,
                s.enabled AND s.call_local_idle AND s.call_media_mode IS NOT NULL
                    AND s.call_seen_at > clock_timestamp() - make_interval(secs => %s)
                    AND r.station_id IS NULL AS callable
            FROM stations s JOIN branches b ON b.code = s.branch_code
            LEFT JOIN machine_operation_reservations r ON r.station_id = s.id
        )
        SELECT * FROM entry WHERE {clause} ORDER BY branch_name, station_id
    """, (seconds("STALE", 30), seconds("STALE", 30), *params)).fetchall()
    return [utc_fields(row) for row in rows]


def eligible_users(conn, target, branch):
    if target == "super_admin":
        return conn.execute("SELECT id FROM staff WHERE role = 'super_admin' ORDER BY id").fetchall()
    return conn.execute("""
        SELECT s.id FROM staff s JOIN staff_branches b ON b.staff_id = s.id
        WHERE s.role = 'branch_admin' AND b.branch_code = %s ORDER BY s.id
    """, (branch,)).fetchall()


@router.get("/config")
def config(actor=Depends(principal)):
    from . import audit_state
    return {"enabled": enabled(), "heartbeat_seconds": seconds("HEARTBEAT", 5),
            "remote_audit_enabled": audit_state.enabled(), "weight_hz": audit_state.rate()}


@router.get("/recipients")
def recipients(actor=Depends(principal), conn=Depends(database)):
    require_enabled()
    if actor["kind"] == "station":
        return [{"target_type": group, "available": bool(eligible_users(conn, group, actor["branch_code"]))}
                for group in ("branch_admin", "super_admin")]
    return directory(conn, actor)


@router.post("/capabilities")
def capabilities(payload: Capability, actor=Depends(principal), conn=Depends(database)):
    require_station(actor)
    machine = lock_station(conn, actor["id"])
    hold = reservation(conn, actor["id"])
    if hold and hold["operation_type"] == "call" and machine["call_media_mode"] != payload.media_mode:
        problem(409, "mode_locked", "The current call holds this machine's media mode.")
    conn.execute("""
        UPDATE stations SET call_media_mode = %s, call_seen_at = clock_timestamp(), call_local_idle = %s,
            remote_audit_version = CASE WHEN %s THEN %s ELSE remote_audit_version END
        WHERE id = %s
    """, (payload.media_mode, payload.local_idle and not hold,
          "remote_audit_version" in payload.model_fields_set or not hold, payload.remote_audit_version, actor["id"]))
    from . import audit_state
    return {"enabled": enabled(), "heartbeat_seconds": seconds("HEARTBEAT", 5),
            "remote_audit_enabled": audit_state.enabled(), "weight_hz": audit_state.rate()}


@router.get("/current")
def current(actor=Depends(principal), conn=Depends(database)):
    where, params = scope(actor)
    if actor["kind"] == "station":
        condition = """
            c.status = ANY(%s) OR EXISTS (
                SELECT 1 FROM machine_operation_reservations r
                WHERE r.operation_id = c.id AND r.operation_type = 'call')
        """
        args = (list(LIVE),)
    else:
        condition = """
            (c.status <> 'RINGING' AND c.accepted_user_id = %s AND c.status = ANY(%s))
            OR (c.status = 'RINGING' AND c.expires_at > clock_timestamp() AND (
                (c.initiator_type = 'los_user' AND c.initiator_id = %s) OR EXISTS (
                    SELECT 1 FROM video_call_notifications n WHERE n.call_id = c.id AND
                        n.recipient_user_id = %s AND n.notification_type = 'incoming' AND n.dismissed_at IS NULL
                )))
            OR (c.status = 'CONNECTING' AND c.initiator_type = 'los_user' AND c.initiator_id = %s)
        """
        args = (actor["id"], list(LIVE), str(actor["id"]), actor["id"], str(actor["id"]))
    row = conn.execute(f"""
        SELECT c.* FROM video_call_sessions c WHERE {where} AND ({condition})
        ORDER BY (c.status <> 'RINGING') DESC, c.requested_at DESC LIMIT 1
    """, (*params, *args)).fetchone()
    return snapshot(conn, actor, row) if row else None


@router.post("", status_code=201)
def create(payload: Create, actor=Depends(principal), conn=Depends(database)):
    signature = f"{payload.target_type}:{payload.station_id or ''}"
    duplicate = lock_request(conn, actor, payload.client_request_id, "create", signature)
    if duplicate:
        return snapshot(conn, actor, duplicate)
    require_enabled()
    if actor["kind"] == "station":
        if payload.target_type == "station" or payload.station_id is not None:
            problem(403, "invalid_recipient", "Choose an administrator group for this machine.")
        station_id = actor["id"]
    else:
        if payload.target_type != "station" or not payload.station_id:
            problem(403, "invalid_recipient", "Choose a machine from your directory.")
        station_id = payload.station_id
    machine = lock_station(conn, station_id)
    if not machine:
        problem(404, "station_not_found", "Machine not found.")
    branch = machine["branch_code"]
    if actor["kind"] == "los_user" and actor["role"] == "branch_admin" and not conn.execute("""
        SELECT 1 FROM staff_branches WHERE staff_id = %s AND branch_code = %s
    """, (actor["id"], branch)).fetchone():
        problem(403, "branch_forbidden", "This machine belongs to another branch.")
    if reservation(conn, station_id):
        problem(409, "machine_busy", "The machine has an operation reserved.")
    if not machine["enabled"] or not machine["call_media_mode"] or not machine["call_seen_at"] or (
        machine["call_seen_at"] <= now() - timedelta(seconds=seconds("STALE", 30))
    ):
        problem(409, "machine_offline", "The machine is unavailable for live calls.")
    if not machine["call_local_idle"]:
        problem(409, "machine_busy", "The machine has not reported local idle.")
    attempts = conn.execute("""
        SELECT count(*) AS total FROM video_call_sessions WHERE initiator_type = %s AND initiator_id = %s
        AND requested_at > clock_timestamp() - interval '1 minute'
    """, (actor["kind"], str(actor["id"]))).fetchone()["total"]
    if attempts >= 6:
        problem(429, "rate_limited", "Too many call requests. Try again in a minute.")
    if actor["kind"] == "los_user":
        assert_admin_available(conn, actor["id"])
        pending = conn.execute("""
            SELECT 1 FROM video_call_sessions
            WHERE initiator_type = 'los_user' AND initiator_id = %s AND status = 'RINGING'
                AND expires_at > clock_timestamp()
        """, (str(actor["id"]),)).fetchone()
        if pending:
            problem(409, "administrator_busy", "Cancel your pending call first.")
    users = [] if payload.target_type == "station" else eligible_users(conn, payload.target_type, branch)
    if payload.target_type != "station" and not users:
        problem(409, "no_recipients", "No administrators are assigned to this group.")
    try:
        call_media.run("probe")
    except call_media.MediaUnavailable:
        problem(503, "media_unavailable", "The LiveKit server is unavailable.")
    call_id = uuid4()
    row = conn.execute("""
        INSERT INTO video_call_sessions (id, station_id, branch_id, initiator_type, initiator_id,
            target_type, target_id, media_mode, livekit_room_name, status, expires_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'RINGING',clock_timestamp() + make_interval(secs => %s))
        RETURNING *
    """, (call_id, station_id, branch, actor["kind"], str(actor["id"]), payload.target_type,
          station_id if payload.target_type == "station" else None, machine["call_media_mode"],
          f"embsys-call-{call_id}", seconds("RING_TIMEOUT", 30))).fetchone()
    conn.execute("""
        INSERT INTO machine_operation_reservations (station_id, operation_type, operation_id, status)
        VALUES (%s, 'call', %s, 'CALL_RESERVED')
    """, (station_id, call_id))
    conn.execute("UPDATE stations SET call_local_idle = false WHERE id = %s", (station_id,))
    for user in users:
        notify(conn, call_id, user["id"], "incoming")
    remember(conn, actor, payload.client_request_id, "create", signature, row)
    event(conn, row, "call.ringing", actor)
    return snapshot(conn, actor, row)


def assert_admin_available(conn, user_id):
    conn.execute("SELECT id FROM staff WHERE id = %s FOR NO KEY UPDATE", (user_id,))
    if conn.execute("""
        SELECT 1 FROM video_call_sessions WHERE accepted_user_id = %s
            AND status IN ('CONNECTING','ACTIVE','RECONNECTING','ENDING')
    """, (user_id,)).fetchone():
        problem(409, "administrator_busy", "The administrator is already in another call.")


@router.get("/history")
def history(q: str = Query("", max_length=120), branch_id: str | None = None,
            status: str | None = None, since: datetime | None = None, until: datetime | None = None,
            limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0),
            actor=Depends(principal), conn=Depends(database)):
    if any(value is not None and value.utcoffset() is None for value in (since, until)):
        problem(422, "timezone_required", "History dates must include a timezone.")
    if status is not None and status not in (*LIVE, *TERMINAL):
        problem(422, "invalid_status", "Choose a valid call status.")
    where, params = scope(actor)
    term = f"%{q}%"
    rows = conn.execute(f"""
        SELECT c.* FROM video_call_sessions c JOIN branches b ON b.code = c.branch_id
        JOIN stations s ON s.id = c.station_id
        LEFT JOIN staff u ON u.id::text = c.initiator_id AND c.initiator_type = 'los_user'
        WHERE {where} AND (%s::text IS NULL OR c.branch_id = %s)
            AND (%s::text IS NULL OR c.status = %s)
            AND (%s::timestamptz IS NULL OR c.requested_at >= %s)
            AND (%s::timestamptz IS NULL OR c.requested_at < %s)
            AND concat_ws(' ', c.station_id, c.branch_id, b.name, s.name, u.name) ILIKE %s
        ORDER BY c.requested_at DESC, c.id DESC LIMIT %s OFFSET %s
    """, (*params, branch_id, branch_id, status, status, since, since, until, until, term, limit, offset)).fetchall()
    return [snapshot(conn, actor, row) for row in rows]


@router.get("/notifications")
def notifications(limit: int = Query(35, ge=1, le=100), actor=Depends(principal), conn=Depends(database)):
    if actor["kind"] != "los_user":
        problem(403, "staff_required", "Administrator credentials are required.")
    where, params = scope(actor)
    rows = conn.execute(f"""
        SELECT c.*, n.id AS notification_id, n.notification_type, n.created_at, n.read_at, n.dismissed_at
        FROM video_call_notifications n JOIN video_call_sessions c ON c.id = n.call_id
        WHERE n.recipient_user_id = %s AND {where}
        ORDER BY n.created_at DESC LIMIT %s
    """, (actor["id"], *params, limit)).fetchall()
    count = conn.execute(f"""
        SELECT count(*) AS unread FROM video_call_notifications n JOIN video_call_sessions c ON c.id = n.call_id
        WHERE n.recipient_user_id = %s AND {where} AND n.read_at IS NULL AND n.dismissed_at IS NULL
    """, (actor["id"], *params)).fetchone()
    return {**count, "items": [
        utc_fields({"id": row["notification_id"], "type": row["notification_type"], "created_at": row["created_at"],
                    "read_at": row["read_at"], "dismissed_at": row["dismissed_at"],
                    "call": snapshot(conn, actor, row)})
        for row in rows
    ]}


@router.post("/notifications/read-all", status_code=204)
@router.post("/notifications/{notification_id}/read", status_code=204)
def read_notification(notification_id: UUID | None = None, actor=Depends(principal), conn=Depends(database)):
    if actor["kind"] != "los_user":
        problem(403, "staff_required", "Administrator credentials are required.")
    where, params = scope(actor)
    updated = conn.execute(f"""
        UPDATE video_call_notifications n SET read_at = coalesce(n.read_at, clock_timestamp())
        FROM video_call_sessions c WHERE n.call_id = c.id AND n.recipient_user_id = %s AND {where}
            AND (%s::uuid IS NULL OR n.id = %s)
    """, (actor["id"], *params, notification_id, notification_id))
    if notification_id and not updated.rowcount:
        problem(404, "notification_not_found", "Notification not found.")


@router.get("/{call_id}")
def detail(call_id: UUID, actor=Depends(principal), conn=Depends(database)):
    return snapshot(conn, actor, load(conn, actor, call_id))


def check_expiry(conn, call):
    if call["status"] == "RINGING" and call["expires_at"] <= now():
        transition(conn, call, "MISSED", reason="ring_timeout")
        conn.commit()
        problem(410, "call_expired", "The ringing window has expired.")
    if call["status"] == "MISSED":
        problem(410, "call_expired", "The ringing window has expired.")


def mutate(action, call_id, payload, actor, conn):
    signature = f"{call_id}:{payload.reason or ''}"
    old = lock_request(conn, actor, payload.client_request_id, action, signature)
    if old:
        return snapshot(conn, actor, old)
    call = load(conn, actor, call_id, lock=True)
    if action == "accept":
        require_enabled()
    check_expiry(conn, call)
    if call["state_version"] != payload.expected_version:
        problem(409, "stale_version", "The call changed. Refresh it and try again.")
    if action == "end":
        if not participant(actor, call):
            problem(403, "not_participant", "Only call participants can end this call.")
        reason = "user_ended" if call["connected_at"] else "user_ended_before_connect"
        if payload.reason == "device_failure":
            reason = "device_failure"
        row = transition(conn, call, "ENDING", actor=actor, reason=reason)
    elif call["status"] != "RINGING":
        problem(409, "not_ringing", "This call is no longer ringing.")
    elif action == "cancel":
        if not owns(actor, call):
            problem(403, "not_caller", "Only the caller can cancel this call.")
        row = transition(conn, call, "CANCELLED", actor=actor, reason="user_cancelled")
    else:
        invitation = invite(conn, actor, call)
        machine_answer = actor["kind"] == "station" and call["target_type"] == "station"
        if not machine_answer and (not invitation or invitation["dismissed_at"]):
            problem(403, "not_invited", "You do not have an active invitation.")
        if action == "accept":
            if machine_answer and not call["local_ready_at"]:
                problem(409, "local_idle_required", "The machine must reserve its local resources first.")
            user_id = int(call["initiator_id"]) if machine_answer else actor["id"]
            if machine_answer and not conn.execute("""
                SELECT 1 FROM staff_branch_access WHERE staff_id = %s AND branch_code = %s
            """, (user_id, call["branch_id"])).fetchone():
                problem(403, "caller_ineligible", "The caller no longer has access to this branch.")
            assert_admin_available(conn, user_id)
            check_expiry(conn, call)
            other_invitees = conn.execute("""
                SELECT recipient_user_id FROM video_call_notifications
                WHERE call_id = %s AND notification_type = 'incoming' AND dismissed_at IS NULL
                    AND recipient_user_id <> %s
            """, (call_id, user_id)).fetchall()
            for user in other_invitees:
                notify(conn, call_id, user["recipient_user_id"], "answered_elsewhere")
            conn.execute("""
                UPDATE video_call_notifications SET read_at = coalesce(read_at, clock_timestamp())
                WHERE call_id = %s AND notification_type = 'incoming' AND dismissed_at IS NULL
            """, (call_id,))
            row = transition(conn, call, "CONNECTING", actor=actor, accepted_user_id=user_id)
        elif machine_answer:
            reason = "local_busy" if payload.reason == "local_busy" else "declined"
            row = transition(conn, call, "DECLINED", actor=actor, reason=reason)
        else:
            conn.execute("""
                UPDATE video_call_notifications SET dismissed_at = clock_timestamp(),
                    read_at = coalesce(read_at, clock_timestamp()) WHERE id = %s
            """, (invitation["id"],))
            notify(conn, call_id, actor["id"], "declined")
            remaining = conn.execute("""
                SELECT 1 FROM video_call_notifications WHERE call_id = %s AND notification_type = 'incoming'
                    AND dismissed_at IS NULL LIMIT 1
            """, (call_id,)).fetchone()
            if remaining:
                row = call
                event(conn, call, "notification.updated", actor, {"recipient": actor["id"]})
            else:
                row = transition(conn, call, "DECLINED", actor=actor, reason="all_declined")
    remember(conn, actor, payload.client_request_id, action, signature, row)
    return snapshot(conn, actor, row)


@router.post("/{call_id}/accept")
def accept(call_id: UUID, payload: Mutation, actor=Depends(principal), conn=Depends(database)):
    return mutate("accept", call_id, payload, actor, conn)


@router.post("/{call_id}/reject")
def reject(call_id: UUID, payload: Mutation, actor=Depends(principal), conn=Depends(database)):
    return mutate("reject", call_id, payload, actor, conn)


@router.post("/{call_id}/cancel")
def cancel(call_id: UUID, payload: Mutation, actor=Depends(principal), conn=Depends(database)):
    return mutate("cancel", call_id, payload, actor, conn)


@router.post("/{call_id}/end")
def end(call_id: UUID, payload: Mutation, actor=Depends(principal), conn=Depends(database)):
    return mutate("end", call_id, payload, actor, conn)


def generation_matches(conn, call, payload):
    hold = reservation(conn, call["station_id"])
    return hold and hold["operation_id"] == call["id"] and hold["generation"] == payload.reservation_generation


@router.post("/{call_id}/local-ready")
def local_ready(call_id: UUID, payload: LocalConfirmation, actor=Depends(principal), conn=Depends(database)):
    require_enabled()
    require_station(actor)
    call = load(conn, actor, call_id, lock=True)
    check_expiry(conn, call)
    if call["status"] not in ("RINGING", *MEDIA) or not generation_matches(conn, call, payload):
        problem(409, "reservation_conflict", "This call does not hold the machine reservation.")
    call = conn.execute("""
        UPDATE video_call_sessions SET local_ready_at = coalesce(local_ready_at, clock_timestamp())
        WHERE id = %s RETURNING *
    """, (call_id,)).fetchone()
    conn.execute("""
        UPDATE machine_operation_reservations SET last_confirmed_at = clock_timestamp() WHERE operation_id = %s
    """, (call_id,))
    return snapshot(conn, actor, call)


@router.post("/{call_id}/cleanup-complete")
def cleanup(call_id: UUID, payload: LocalConfirmation, actor=Depends(principal), conn=Depends(database)):
    require_station(actor)
    call = load(conn, actor, call_id, lock=True)
    if call["cleanup_at"]:
        return snapshot(conn, actor, call)
    if call["status"] not in (*TERMINAL, "ENDING") or not generation_matches(conn, call, payload):
        problem(409, "reservation_conflict", "There is no matching call to clean up.")
    conn.execute("""
        UPDATE stations SET call_seen_at = clock_timestamp(), call_local_idle = true WHERE id = %s
    """, (actor["id"],))
    call = conn.execute("""
        UPDATE video_call_sessions SET cleanup_at = coalesce(cleanup_at, clock_timestamp())
        WHERE id = %s RETURNING *
    """, (call_id,)).fetchone()
    release_if_safe(conn, call)
    return snapshot(conn, actor, call)


def media_authorize(conn, call, actor, role):
    if not participant(actor, call) or (actor["kind"] == "station") != role.startswith("station_"):
        problem(403, "media_forbidden", "This participant role is not authorized.")
    if role not in call_media.roles(call):
        problem(403, "media_role_forbidden", "This media role is unavailable for the selected mode.")
    if call["status"] not in MEDIA:
        problem(409, "media_not_accepted", "Media is only available after acceptance.")
    if actor["kind"] == "station" and not call["local_ready_at"]:
        problem(409, "local_idle_required", "The machine must reserve its local resources first.")


@router.post("/{call_id}/media-token")
def token(call_id: UUID, payload: MediaRole, actor=Depends(principal), conn=Depends(database)):
    require_enabled()
    call = load(conn, actor, call_id, lock=True)
    media_authorize(conn, call, actor, payload.participant_role)
    if call["deadline_at"] and call["deadline_at"] <= now():
        problem(410, "media_timeout", "The media connection window has expired.")
    if not call["room_ready_at"]:
        problem(503, "room_pending", "The LiveKit room is being prepared.")
    try:
        result = call_media.join_token(call, payload.participant_role)
    except call_media.MediaUnavailable:
        problem(503, "media_unavailable", "The LiveKit server is unavailable.")
    conn.execute("""
        UPDATE video_call_sessions SET token_until = greatest(token_until, %s) WHERE id = %s
    """, (result["expires_at"], call_id))
    return result


@router.post("/{call_id}/heartbeat")
@router.post("/{call_id}/media-status")
def media_status(call_id: UUID, payload: MediaStatus, actor=Depends(principal), conn=Depends(database)):
    call = load(conn, actor, call_id, lock=True)
    media_authorize(conn, call, actor, payload.participant_role)
    conn.execute("""
        INSERT INTO video_call_media_status (call_id, role, connection_state, video_ready, audio_ready,
            audio_track_sid, video_track_sid)
        VALUES (%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (call_id, role) DO UPDATE SET connection_state = excluded.connection_state,
            video_ready = excluded.video_ready, audio_ready = excluded.audio_ready,
            audio_track_sid = excluded.audio_track_sid, video_track_sid = excluded.video_track_sid,
            confirmed_at = clock_timestamp()
    """, (call_id, payload.participant_role, payload.connection_state, payload.video_ready, payload.audio_ready,
          payload.audio_track_sid, payload.video_track_sid))
    if actor["kind"] == "station":
        conn.execute("""
            UPDATE machine_operation_reservations SET last_confirmed_at = clock_timestamp()
            WHERE operation_type = 'call' AND operation_id = %s
        """, (call_id,))
    return snapshot(conn, actor, call)
