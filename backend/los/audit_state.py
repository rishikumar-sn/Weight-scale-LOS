"""Reservation checks, transient telemetry, and audit lifecycle hooks."""
import os
from datetime import timedelta
from decimal import Decimal

from fastapi.encoders import jsonable_encoder
from psycopg.types.json import Jsonb

from .call_state import enabled as calls_enabled, event, load, now, participant, problem
from .machine_operations import reservation

PENDING = ("REQUESTED", "RECEIVED", "PROCESSING")
TARGETS = ("INDIVIDUAL", "COMBINED", "EMPTY_PACKET", "SEALED_PACKET")
MACHINE_ACTIONS = ("CAPTURE_EVIDENCE", "SCAN_PACKET", "CAPTURE_WEIGHT", "CAPTURE_JEWELLERY_IMAGE", "CHECK_SCALE_STATUS")
ACTION_STATES = {
    "REQUESTED": "audit.action.requested", "RECEIVED": "audit.action.received",
    "PROCESSING": "audit.action.processing", "COMPLETED": "audit.action.completed",
    "FAILED": "audit.action.failed", "CANCELLED": "audit.action.cancelled", "EXPIRED": "audit.action.expired",
}


def enabled():
    return calls_enabled() and os.getenv("REMOTE_AUDIT_ENABLED", "").lower() in {"1", "true", "yes"}


def rate():
    return min(10, max(1, int(os.getenv("REMOTE_AUDIT_WEIGHT_HZ", "5"))))


def stale_seconds():
    return max(1, int(os.getenv("REMOTE_AUDIT_STALE_SECONDS", "3")))


def scope_call(conn, actor, call_id, *, machine=False, active=False, lock=False, generation=None):
    if not enabled():
        problem(503, "audit_disabled", "Remote auditing is disabled.")
    call = load(conn, actor, call_id, lock=lock)
    if (actor["kind"] == "station") != machine or not participant(actor, call):
        problem(403, "audit_participant_required", "Only the accepted call auditor and assigned machine can use this operation.")
    if active:
        hold = reservation(conn, call["station_id"])
        if (call["status"] != "ACTIVE" or not hold or hold["operation_type"] != "call"
                or hold["operation_id"] != call_id or hold["status"] != "CALL_ACTIVE"
                or (generation is not None and generation != hold["generation"])):
            problem(409, "audit_reservation_unavailable", "The active call reservation is unavailable or has changed.")
        machine_row = conn.execute("SELECT remote_audit_version FROM stations WHERE id = %s",
                                   (call["station_id"],)).fetchone()
        if machine_row["remote_audit_version"] != 1:
            problem(409, "audit_unsupported", "This machine has not enabled remote auditing.")
        call["reservation_generation"] = hold["generation"]
    return call


def session(conn, call, *, editing=False, required=True):
    audit = conn.execute("SELECT * FROM remote_audit_sessions WHERE call_id = %s", (call["id"],)).fetchone()
    if required and not audit:
        problem(404, "audit_not_found", "Start an audit first.")
    if editing and audit["status"] != "IN_PROGRESS":
        problem(409, "audit_closed", "This audit has ended.")
    return audit


def action_event(conn, call, action, actor=None):
    event(conn, call, ACTION_STATES[action["status"]], actor, {
        "action_id": str(action["action_id"]), "audit_id": str(action["audit_id"]),
        "status": action["status"], "action_type": action["action_type"],
    })


def set_action_status(conn, call, action, status, actor=None, result=None, submission=None):
    updated = conn.execute("""
        UPDATE remote_audit_actions SET status = %s, updated_at = clock_timestamp(), result = %s, submission = %s
        WHERE action_id = %s RETURNING *
    """, (status, Jsonb(result) if result is not None else None,
          Jsonb(submission) if submission is not None else None, action["action_id"])).fetchone()
    action_event(conn, call, updated, actor)
    return updated


def expire_actions(conn, call, *, cancel=False):
    rows = conn.execute("""
        UPDATE remote_audit_actions SET status = %s, updated_at = clock_timestamp()
        WHERE call_id = %s AND status = ANY(%s) AND (%s OR expires_at <= clock_timestamp())
        RETURNING *
    """, ("CANCELLED" if cancel else "EXPIRED", call["id"], list(PENDING), cancel)).fetchall()
    for row in rows:
        action_event(conn, call, row)


def on_call_transition(conn, call):
    if call["status"] in ("RECONNECTING", "ENDING"):
        conn.execute("DELETE FROM call_weight_live WHERE call_id = %s", (call["id"],))
    if call["status"] != "ENDING":
        return
    expire_actions(conn, call, cancel=True)
    audit = conn.execute("""
        UPDATE remote_audit_sessions SET status = 'INCOMPLETE', ended_at = clock_timestamp()
        WHERE call_id = %s AND status = 'IN_PROGRESS' RETURNING *
    """, (call["id"],)).fetchone()
    if audit:
        conn.execute("""
            UPDATE remote_audit_loan_links SET status = 'INCOMPLETE' WHERE audit_id = %s AND status = 'IN_PROGRESS'
        """, (audit["id"],))
        from .audit_report import archive
        event(conn, call, "audit.completed", metadata={"audit_id": str(audit["id"]), "status": audit["status"]})
        archive(conn, audit)


def latest(conn, call):
    if call["status"] != "ACTIVE":
        return {"valid": False, "status": "CALL_DISCONNECTED", "reading": None, "server_time": now(), "stale_seconds": stale_seconds()}
    state = conn.execute("SELECT * FROM call_weight_live WHERE call_id = %s", (call["id"],)).fetchone()
    stamp = now()
    reading = state["samples"][-1] if state else None
    if not reading:
        return {"valid": False, "status": "NO_READING", "reading": None, "server_time": stamp, "stale_seconds": stale_seconds()}
    age = stamp - reading_time(reading)
    valid = state["received_at"] > stamp - timedelta(seconds=stale_seconds()) and age <= timedelta(seconds=stale_seconds())
    status = ("CONNECTED" if reading["connected"] else "SCALE_DISCONNECTED") if valid else "STALE"
    return {"valid": valid and reading["connected"], "status": status,
            "reading": reading if status == "CONNECTED" else None,
            "last_received_at": state["received_at"], "server_time": stamp, "stale_seconds": stale_seconds()}


def reading_time(reading):
    from datetime import datetime
    return datetime.fromisoformat(reading["reading_at"])


def stable_sample(conn, call, reading_id, target):
    live = latest(conn, call)
    reading = live["reading"]
    if not live["valid"] or reading["reading_id"] != str(reading_id):
        problem(409, "weight_stale", "Select a current reading from the connected scale.")
    policy = conn.execute("""
        SELECT * FROM remote_audit_weight_policies WHERE target = %s AND precision = %s
    """, (target, reading["precision"])).fetchone()
    if not policy:
        problem(409, "weight_policy_missing", "No tolerance is configured for this target and scale precision.")
    if reading["stable"] is True:
        return reading, policy, "HARDWARE_STABLE"
    if reading["stable"] is False:
        problem(409, "weight_unstable", "The scale reports an unstable reading.")
    count = policy["fallback_samples"]
    if count:
        samples = conn.execute("SELECT samples FROM call_weight_live WHERE call_id = %s",
                               (call["id"],)).fetchone()["samples"][-count:]
        cutoff = now() - timedelta(seconds=stale_seconds())
        if len(samples) == count and all(
            s["connected"] and s["stable"] is None and s["precision"] == reading["precision"]
            and s["mode"] == reading["mode"] and reading_time(s) >= cutoff for s in samples
        ):
            weights = [Decimal(s["weight_g"]) for s in samples]
            span = reading_time(samples[-1]) - reading_time(samples[0])
            if span.total_seconds() >= (count - 1) / (2 * rate()) and max(weights) - min(weights) <= policy["fallback_spread_g"]:
                return reading, policy, "POLICY_STABLE"
    problem(409, "weight_unstable", "The reading does not satisfy the configured stability policy.")


def public_action(row):
    return {key: value for key, value in row.items() if key not in {"request_id", "request_body", "submission"}}


def as_json(value):
    return Jsonb(jsonable_encoder(value, custom_encoder={Decimal: str}))
