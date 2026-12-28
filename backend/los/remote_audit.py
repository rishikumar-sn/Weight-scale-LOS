"""HTTP contract for the EMBSYS Remote Audit Workspace."""
from datetime import timedelta
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import AwareDatetime, Field, StrictBool, StringConstraints, model_validator

from . import audit_state as state
from .call_state import event, now, problem
from .calls import Payload, principal
from .db import database

router = APIRouter(tags=["Remote audit"])
CALL = "/calls/{call_id}"
Language = Literal["en", "ta", "hi"]
Target = Literal["INDIVIDUAL", "COMBINED", "EMPTY_PACKET", "SEALED_PACKET"]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000, pattern=r"^[^\x00]+$")]
Weight = Annotated[Decimal, Field(ge=-1_000_000, le=1_000_000, decimal_places=6, allow_inf_nan=False)]
Tolerance = Annotated[Decimal, Field(ge=0, le=1_000_000, decimal_places=6, allow_inf_nan=False)]


class Generation(Payload):
    reservation_generation: UUID


class Telemetry(Generation):
    reading_id: UUID
    reading_at: AwareDatetime
    connected: StrictBool
    weight_g: Weight | None = None
    precision: int | None = Field(default=None, ge=0, le=6, strict=True)
    stable: StrictBool | None = None
    mode: Literal["GROSS", "NET"] | None = None

    @model_validator(mode="after")
    def check_reading(self):
        if self.connected:
            if self.weight_g is None or self.precision is None:
                raise ValueError("Connected readings need weight_g and precision.")
            if self.weight_g != round(self.weight_g, self.precision):
                raise ValueError("The reading exceeds its declared precision.")
        elif any(value is not None for value in (self.weight_g, self.precision, self.stable, self.mode)):
            raise ValueError("A disconnected reading cannot contain measurements.")
        return self


class Message(Payload):
    request_id: UUID
    language: Language
    template_id: UUID | None = None
    content: Text | None = None

    @model_validator(mode="after")
    def check_content(self):
        if (self.template_id is None) == (self.content is None):
            raise ValueError("Supply one template_id or custom content.")
        return self


class Acknowledgement(Generation):
    status: Literal["DELIVERED", "ACKNOWLEDGED"]


class Translations(Payload):
    en: Text
    ta: Text
    hi: Text


class Template(Payload):
    category: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80, pattern=r"^[^\x00]+$")]
    translations: Translations
    enabled: StrictBool = True


class Policy(Payload):
    tolerance_g: Tolerance
    fallback_samples: int = Field(ge=0, le=20)
    fallback_spread_g: Tolerance

    @model_validator(mode="after")
    def check_count(self):
        if self.fallback_samples in (1, 2):
            raise ValueError("Use at least three samples or set zero to disable fallback.")
        return self


def require_staff(actor, *, manager=False):
    if not state.enabled():
        problem(503, "audit_disabled", "Remote auditing is disabled.")
    if actor["kind"] != "los_user" or (manager and actor["role"] != "super_admin"):
        problem(403, "audit_permission_required", "This operation requires an authorized administrator.")


@router.post(CALL + "/audits", status_code=201)
def start(call_id: UUID, actor=Depends(principal), conn=Depends(database)):
    call = state.scope_call(conn, actor, call_id, active=True, lock=True)
    audit = state.session(conn, call, required=False)
    if audit is None:
        audit = conn.execute("""
            INSERT INTO remote_audit_sessions (call_id, station_id, auditor_id) VALUES (%s, %s, %s)
            RETURNING *
        """, (call_id, call["station_id"], actor["id"])).fetchone()
        event(conn, call, "audit.started", actor, {"audit_id": str(audit["id"])})
    return audit


@router.get(CALL + "/audits")
def current_audit(call_id: UUID, actor=Depends(principal), conn=Depends(database)):
    call = state.scope_call(conn, actor, call_id)
    return state.session(conn, call, required=False)


@router.get(CALL + "/weight/latest")
def latest(call_id: UUID, actor=Depends(principal), conn=Depends(database)):
    call = state.scope_call(conn, actor, call_id, machine=actor["kind"] == "station")
    return state.latest(conn, call)


@router.post(CALL + "/telemetry", status_code=204)
def telemetry(call_id: UUID, payload: Telemetry, actor=Depends(principal), conn=Depends(database)):
    call = state.scope_call(conn, actor, call_id, machine=True, active=True, lock=True,
                            generation=payload.reservation_generation)
    stamp = now()
    if not stamp - timedelta(seconds=state.stale_seconds()) < payload.reading_at <= stamp:
        problem(422, "reading_time_invalid", "Send a recent timezone-aware reading using a synchronized clock.")
    current = conn.execute("SELECT * FROM call_weight_live WHERE call_id = %s",
                           (call_id,)).fetchone()
    samples = current["samples"] if current and current["generation"] == call["reservation_generation"] else []
    reading = payload.model_dump(mode="json", exclude={"reservation_generation"})
    for sample in samples:
        if sample["reading_id"] == reading["reading_id"]:
            if sample != reading:
                problem(409, "reading_id_conflict", "The reading ID has already been used.")
            return
    if samples and payload.reading_at <= state.reading_time(samples[-1]):
        problem(409, "reading_out_of_order", "Send readings in capture order.")
    if samples and samples[-1]["connected"] == payload.connected and stamp - current["received_at"] < timedelta(seconds=0.8 / state.rate()):
        problem(429, "weight_rate_exceeded", "Reduce the scale update rate.")
    conn.execute("""
        INSERT INTO call_weight_live (call_id, generation, received_at, samples) VALUES (%s, %s, %s, %s)
        ON CONFLICT (call_id) DO UPDATE SET generation = EXCLUDED.generation,
            received_at = EXCLUDED.received_at, samples = EXCLUDED.samples
    """, (call_id, payload.reservation_generation, stamp, state.as_json([*samples[-19:], reading])))


def message_view(row):
    return {
        **{key: value for key, value in row.items() if key != "request_id"},
        "status": "ACKNOWLEDGED" if row["acknowledged_at"] else "DELIVERED" if row["delivered_at"] else "SENT",
    }


@router.post(CALL + "/messages", status_code=201)
def send_message(call_id: UUID, payload: Message, actor=Depends(principal), conn=Depends(database)):
    call = state.scope_call(conn, actor, call_id, lock=True)
    old = conn.execute("SELECT * FROM call_messages WHERE call_id = %s AND request_id = %s",
                       (call_id, payload.request_id)).fetchone()
    if old:
        if (old["language"] != payload.language or old["template_id"] != payload.template_id
                or (payload.content is not None and old["content"] != payload.content)):
            problem(409, "message_id_conflict", "The message request ID has already been used.")
        return message_view(old)
    state.scope_call(conn, actor, call_id, active=True)
    content = payload.content
    if payload.template_id:
        template = conn.execute("SELECT translations FROM quick_chat_templates WHERE id = %s AND enabled",
                                (payload.template_id,)).fetchone()
        if not template:
            problem(404, "template_not_found", "This template is unavailable.")
        content = template["translations"][payload.language]
    row = conn.execute("""
        INSERT INTO call_messages (call_id, sender_id, request_id, template_id, language, content)
        VALUES (%s, %s, %s, %s, %s, %s) RETURNING *
    """, (call_id, actor["id"], payload.request_id, payload.template_id, payload.language, content)).fetchone()
    event(conn, call, "call.message.created", actor, {"message_id": str(row["id"])})
    return message_view(row)


@router.get(CALL + "/messages")
def messages(call_id: UUID, actor=Depends(principal), conn=Depends(database)):
    state.scope_call(conn, actor, call_id, machine=actor["kind"] == "station")
    return [message_view(row) for row in conn.execute("""
        SELECT m.*, s.name AS sender_name FROM call_messages m JOIN staff s ON s.id = m.sender_id
        WHERE m.call_id = %s ORDER BY m.sent_at, m.id
    """, (call_id,))]


@router.post(CALL + "/messages/{message_id}/ack")
def acknowledge(call_id: UUID, message_id: UUID, payload: Acknowledgement,
                actor=Depends(principal), conn=Depends(database)):
    call = state.scope_call(conn, actor, call_id, machine=True, active=True, lock=True,
                            generation=payload.reservation_generation)
    row = conn.execute("SELECT * FROM call_messages WHERE id = %s AND call_id = %s",
                       (message_id, call_id)).fetchone()
    if not row:
        problem(404, "message_not_found", "Message not found.")
    if payload.status == "ACKNOWLEDGED" and not row["delivered_at"]:
        problem(409, "message_not_delivered", "Confirm delivery before acknowledging.")
    field, kind = {
        "DELIVERED": ("delivered_at", "call.message.delivered"),
        "ACKNOWLEDGED": ("acknowledged_at", "call.message.acknowledged"),
    }[payload.status]
    if row[field] is None:
        row = conn.execute(f"UPDATE call_messages SET {field} = clock_timestamp() WHERE id = %s RETURNING *",
                           (message_id,)).fetchone()
        event(conn, call, kind, actor, {"message_id": str(message_id)})
    return message_view(row)


@router.get("/quick-chat-templates")
def templates(all_templates: bool = False, actor=Depends(principal), conn=Depends(database)):
    require_staff(actor, manager=all_templates)
    return conn.execute("""
        SELECT * FROM quick_chat_templates WHERE enabled OR %s ORDER BY category, translations->>'en'
    """, (all_templates,)).fetchall()


@router.post("/quick-chat-templates", status_code=201)
def add_template(payload: Template, actor=Depends(principal), conn=Depends(database)):
    require_staff(actor, manager=True)
    return conn.execute("""
        INSERT INTO quick_chat_templates (category, translations, enabled) VALUES (%s, %s, %s)
        RETURNING *
    """, (payload.category, state.as_json(payload.translations), payload.enabled)).fetchone()


@router.put("/quick-chat-templates/{template_id}")
def update_template(template_id: UUID, payload: Template, actor=Depends(principal), conn=Depends(database)):
    require_staff(actor, manager=True)
    row = conn.execute("""
        UPDATE quick_chat_templates SET category = %s, translations = %s, enabled = %s,
            updated_at = clock_timestamp() WHERE id = %s RETURNING *
    """, (payload.category, state.as_json(payload.translations), payload.enabled, template_id)).fetchone()
    if not row:
        problem(404, "template_not_found", "This template is unavailable.")
    return row


@router.get("/audit-weight-policies")
def policies(actor=Depends(principal), conn=Depends(database)):
    require_staff(actor)
    return conn.execute("SELECT * FROM remote_audit_weight_policies ORDER BY target, precision").fetchall()


@router.put("/audit-weight-policies/{target}/{precision}")
def upsert_policy(target: Target, precision: Annotated[int, Field(ge=0, le=6)], payload: Policy,
                  actor=Depends(principal), conn=Depends(database)):
    require_staff(actor, manager=True)
    return conn.execute("""
        INSERT INTO remote_audit_weight_policies (target, precision, tolerance_g, fallback_samples, fallback_spread_g)
        VALUES (%s, %s, %s, %s, %s) ON CONFLICT (target, precision) DO UPDATE SET
        tolerance_g = EXCLUDED.tolerance_g, fallback_samples = EXCLUDED.fallback_samples,
        fallback_spread_g = EXCLUDED.fallback_spread_g RETURNING *
    """, (target, precision, payload.tolerance_g, payload.fallback_samples, payload.fallback_spread_g)).fetchone()
