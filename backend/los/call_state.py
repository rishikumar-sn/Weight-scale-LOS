"""Transactional call lifecycle. Call rows serialize transitions and media access."""
import os
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from psycopg.types.json import Jsonb

from .machine_operations import reservation

LIVE = ("RINGING", "CONNECTING", "ACTIVE", "RECONNECTING", "ENDING")
TERMINAL = ("COMPLETED", "DECLINED", "CANCELLED", "MISSED", "FAILED")
MEDIA = ("CONNECTING", "ACTIVE", "RECONNECTING")
TRANSITIONS = {
    "RINGING": ("CONNECTING", "DECLINED", "CANCELLED", "MISSED", "FAILED"),
    "CONNECTING": ("ACTIVE", "ENDING"),
    "ACTIVE": ("RECONNECTING", "ENDING"),
    "RECONNECTING": ("ACTIVE", "ENDING"),
    "ENDING": ("COMPLETED", "CANCELLED", "FAILED"),
}
FIELDS = ("station_id", "branch_id", "initiator_type", "initiator_id", "target_type", "accepted_user_id",
          "status", "media_mode", "state_version", "requested_at", "expires_at", "accepted_at",
          "connected_at", "ended_at", "end_reason")


def enabled():
    return os.getenv("LIVE_CALLS_ENABLED", "").lower() in {"1", "true", "yes"}


def now():
    return datetime.now(UTC)


def utc_fields(record):
    return {key: value.astimezone(UTC) if isinstance(value, datetime) else value
            for key, value in record.items()}


def seconds(setting, default):
    return max(1, int(os.getenv(f"CALL_{setting}_SECONDS", str(default))))


def problem(status, code, message):
    raise HTTPException(status, {"code": code, "message": message})


def scope(actor, alias="c"):
    if actor["kind"] == "station":
        return f"{alias}.station_id = %s", (actor["id"],)
    if actor["role"] == "super_admin":
        return "true", ()
    return (f"EXISTS (SELECT 1 FROM staff_branches sb WHERE sb.staff_id = %s AND sb.branch_code = {alias}.branch_id)",
            (actor["id"],))


def owns(actor, call):
    return actor["kind"] == call["initiator_type"] and str(actor["id"]) == call["initiator_id"]


def invite(conn, actor, call):
    if actor["kind"] == "station" or call["target_type"] != actor["role"]:
        return None
    return conn.execute("""
        SELECT id, dismissed_at FROM video_call_notifications
        WHERE call_id = %s AND recipient_user_id = %s AND notification_type = 'incoming'
    """, (call["id"], actor["id"])).fetchone()


def participant(actor, call):
    if actor["kind"] == "station":
        return actor["id"] == call["station_id"]
    return actor["id"] == call["accepted_user_id"]


def snapshot(conn, actor, call):
    result = {key: call[key] for key in FIELDS}
    result.update(call_id=call["id"], server_time=now(), deadline_at=call["deadline_at"],
                  heartbeat_seconds=seconds("HEARTBEAT", 5))
    result.update(conn.execute("""
        SELECT s.name AS machine_name, s.remote_audit_version, b.name AS branch_name, u.name AS accepted_user_name,
               coalesce(i.name, s.name) AS caller_name
        FROM stations s CROSS JOIN branches b
        LEFT JOIN staff u ON u.id = %s
        LEFT JOIN staff i ON i.id::text = %s AND %s = 'los_user'
        WHERE s.id = %s AND b.code = %s
    """, (call["accepted_user_id"], call["initiator_id"], call["initiator_type"],
          call["station_id"], call["branch_id"])).fetchone())
    invitation = invite(conn, actor, call) if call["status"] == "RINGING" else None
    result.update(outgoing=owns(actor, call),
                  can_answer=call["status"] == "RINGING" and call["expires_at"] > now() and (
                      (actor["kind"] == "station" and call["target_type"] == "station")
                      or bool(invitation and invitation["dismissed_at"] is None)),
                  can_end=call["status"] in MEDIA and participant(actor, call),
                  can_cancel=call["status"] == "RINGING" and owns(actor, call))
    if actor["kind"] == "station":
        hold = reservation(conn, call["station_id"])
        if hold and hold["operation_id"] == call["id"]:
            result.update(reservation_generation=hold["generation"], cleanup_required=call["cleanup_at"] is None
                          and call["status"] in (*TERMINAL, "ENDING"))
    return utc_fields(result)


def load(conn, actor, call_id, *, lock=False):
    clause, params = scope(actor)
    suffix = "FOR UPDATE OF c" if lock else ""
    call = conn.execute(f"SELECT * FROM video_call_sessions c WHERE c.id = %s AND {clause} {suffix}",
                        (call_id, *params)).fetchone()
    if not call:
        problem(404, "call_not_found", "Call not found.")
    return call


def event(conn, call, event_type, actor=None, metadata=None):
    # Serialize outbox insertion so polling cursors cannot skip a later commit
    # with a lower event ID. Acquire after all other shared locks.
    conn.execute("SELECT pg_advisory_xact_lock(72814001)")
    conn.execute("""
        INSERT INTO video_call_events (call_id, event_type, actor_type, actor_id, state_version, metadata)
        VALUES (%s, %s, %s, %s, %s, %s)
    """, (call["id"], event_type, actor["kind"] if actor else "system",
          str(actor["id"]) if actor else None, call["state_version"], Jsonb(metadata or {})))


def notify(conn, call_id, user_id, kind):
    conn.execute("""
        INSERT INTO video_call_notifications (call_id, recipient_user_id, notification_type)
        VALUES (%s, %s, %s) ON CONFLICT DO NOTHING
    """, (call_id, user_id, kind))


def release_if_safe(conn, call):
    if call["status"] not in TERMINAL or not call["cleanup_at"]:
        return
    if call["room_requested"] and not call["room_deleted_at"]:
        return
    conn.execute("""
        DELETE FROM machine_operation_reservations WHERE station_id = %s
            AND operation_type = 'call' AND operation_id = %s
    """, (call["station_id"], call["id"]))


def transition(conn, call, status, *, actor=None, reason=None, accepted_user_id=None):
    if status not in TRANSITIONS.get(call["status"], ()):
        problem(409, "invalid_transition", "This action is no longer available.")
    stamp = now()
    deadline = (
        stamp + timedelta(seconds=seconds("CONNECT_TIMEOUT", 15)) if status == "CONNECTING"
        else stamp + timedelta(seconds=seconds("RECONNECT_TIMEOUT", 30)) if status == "RECONNECTING"
        else None
    )
    row = conn.execute("""
        UPDATE video_call_sessions SET status = %s, state_version = state_version + 1,
            deadline_at = %s, updated_at = %s, end_reason = coalesce(%s, end_reason),
            accepted_user_id = coalesce(%s, accepted_user_id), accepted_at = coalesce(%s, accepted_at),
            connected_at = coalesce(connected_at, %s), ended_at = coalesce(%s, ended_at),
            room_requested = room_requested OR %s
        WHERE id = %s AND state_version = %s RETURNING *
    """, (status, deadline, stamp, reason, accepted_user_id, stamp if status == "CONNECTING" else None,
          stamp if status == "ACTIVE" else None, stamp if status in TERMINAL else None,
          status == "CONNECTING", call["id"], call["state_version"])).fetchone()
    if row is None:
        problem(409, "stale_version", "The call changed. Refresh it and try again.")
    hold = {"ACTIVE": "CALL_ACTIVE", "RECONNECTING": "CALL_RECONNECTING",
            "ENDING": "RECOVERY_REQUIRED"}.get(status)
    if status in TERMINAL:
        hold = "RECOVERY_REQUIRED"
        users = conn.execute("""
            SELECT recipient_user_id FROM video_call_notifications
            WHERE call_id = %s AND notification_type = 'incoming' AND dismissed_at IS NULL
        """, (call["id"],)).fetchall()
        recipients = {user["recipient_user_id"] for user in users}
        if call["initiator_type"] == "los_user":
            recipients.add(int(call["initiator_id"]))
        if row["accepted_user_id"]:
            recipients = {row["accepted_user_id"], int(call["initiator_id"])} if call["initiator_type"] == "los_user" else {row["accepted_user_id"]}
        for recipient in recipients:
            notify(conn, call["id"], recipient, status.lower())
    if hold:
        conn.execute("""
            UPDATE machine_operation_reservations SET status = %s
            WHERE operation_id = %s AND operation_type = 'call'
        """, (hold, call["id"]))
    release_if_safe(conn, row)
    if status in ("RECONNECTING", "ENDING"):
        from .audit_state import on_call_transition
        on_call_transition(conn, row)
    event(conn, row, f"call.{status.lower()}", actor, {"end_reason": reason} if reason else None)
    return row
