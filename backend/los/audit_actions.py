"""Remote machine commands and auditor decisions."""
import os
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, File, Form, UploadFile
from PIL import Image
from pydantic import AwareDatetime, Field, ValidationError

from . import audit_state as state
from .audit_loans import Recognition, loan_link, reference, scan_result
from .call_state import event, now, problem
from .calls import Payload, principal
from .db import database
from .media import read_media
from .remote_audit import CALL, Generation, Target, Text, router

Decision = Literal["PASSED", "FAILED", "REVIEW_REQUIRED", "INCOMPLETE"]
ActionType = Literal[
    "CAPTURE_EVIDENCE", "SCAN_PACKET", "CAPTURE_WEIGHT", "CAPTURE_JEWELLERY_IMAGE", "CHECK_SCALE_STATUS",
    "VERIFY_COUNT", "VERIFY_HALLMARK", "COMPARE_JEWELLERY", "OBSERVATION", "DISCREPANCY", "CONFIRM_WEIGHT",
    "COMPLETE_LOAN", "COMPLETE_AUDIT",
]


class Action(Payload):
    request_id: UUID
    action_type: ActionType
    audit_loan_id: UUID | None = None
    target: Target | None = None
    item_number: int | None = Field(default=None, ge=1, le=999, strict=True)
    count: int | None = Field(default=None, ge=0, le=999, strict=True)
    decision: Decision | None = None
    visual_result: Literal["MATCH", "MISMATCH", "UNCERTAIN"] | None = None
    notes: Text | None = None
    evidence_action_id: UUID | None = None


class Status(Generation):
    status: Literal["RECEIVED", "PROCESSING", "FAILED"]
    error: Text | None = None


class Result(Generation):
    captured_at: AwareDatetime | None = None
    recognition: Recognition | None = None
    reading_id: UUID | None = None
    camera_name: Text | None = None
    operator_name: Text | None = None
    width: int | None = Field(default=None, ge=1, le=24000000, strict=True)
    height: int | None = Field(default=None, ge=1, le=24000000, strict=True)
    frame_sequence: int | None = Field(default=None, ge=0, strict=True)


LOAN_REQUIRED = {
    "CAPTURE_WEIGHT", "CAPTURE_JEWELLERY_IMAGE", "VERIFY_COUNT", "VERIFY_HALLMARK",
    "COMPARE_JEWELLERY", "CONFIRM_WEIGHT", "COMPLETE_LOAN",
}
ACTION_FIELDS = {
    "CAPTURE_EVIDENCE": set(), "SCAN_PACKET": set(), "CHECK_SCALE_STATUS": set(),
    "CAPTURE_WEIGHT": {"target", "item_number"}, "CAPTURE_JEWELLERY_IMAGE": {"item_number"},
    "VERIFY_COUNT": {"count", "notes"}, "VERIFY_HALLMARK": {"visual_result", "notes", "evidence_action_id", "item_number"},
    "COMPARE_JEWELLERY": {"visual_result", "notes", "evidence_action_id", "item_number"},
    "OBSERVATION": {"notes"}, "DISCREPANCY": {"notes"}, "CONFIRM_WEIGHT": {"evidence_action_id", "visual_result", "notes"},
    "COMPLETE_LOAN": {"decision", "notes"}, "COMPLETE_AUDIT": {"decision", "notes"},
}


def command(conn, call, action_id):
    action = conn.execute("SELECT * FROM remote_audit_actions WHERE call_id = %s AND action_id = %s",
                          (call["id"], action_id)).fetchone()
    if not action:
        problem(404, "action_not_found", "Action not found.")
    return action


def machine_command(conn, actor, call_id, action_id, generation):
    call = state.scope_call(conn, actor, call_id, machine=True, active=True, lock=True, generation=generation)
    action = command(conn, call, action_id)
    if action["reservation_generation"] != generation or action["action_type"] not in state.MACHINE_ACTIONS:
        problem(409, "action_reservation_conflict", "This action does not belong to the machine reservation.")
    if action["expires_at"] <= now():
        problem(410, "action_expired", "This command has expired.")
    return call, action


def permitted_idempotent_action(conn, call, payload):
    old = conn.execute("SELECT * FROM remote_audit_actions WHERE call_id = %s AND request_id = %s",
                       (call["id"], payload.request_id)).fetchone()
    if old and old["request_body"] != payload.model_dump(mode="json"):
        problem(409, "action_id_conflict", "The request ID has already been used for another command.")
    return old


def insert_action(conn, call, audit, actor, payload, parameters):
    action = conn.execute("""
        INSERT INTO remote_audit_actions (call_id,audit_id,audit_loan_id,station_id,reservation_generation,
            action_type,parameters,requested_by,expires_at,request_id,request_body)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *
    """, (call["id"], audit["id"], payload.audit_loan_id, call["station_id"], call["reservation_generation"],
          payload.action_type, state.as_json(parameters), actor["id"],
          now() + timedelta(seconds=max(10, int(os.getenv("REMOTE_AUDIT_ACTION_SECONDS", "45")))),
          payload.request_id, state.as_json(payload))).fetchone()
    state.action_event(conn, call, action, actor)
    return action


def validate_parameters(payload, parameters):
    action_type = payload.action_type
    if parameters.keys() - ACTION_FIELDS[action_type]:
        problem(422, "invalid_action_parameters", "This action does not accept one or more supplied parameters.")
    required = {
        "CAPTURE_WEIGHT": ("target",), "VERIFY_COUNT": ("count",), "VERIFY_HALLMARK": ("visual_result",),
        "COMPARE_JEWELLERY": ("visual_result", "evidence_action_id", "item_number"),
        "OBSERVATION": ("notes",), "DISCREPANCY": ("notes",),
        "CONFIRM_WEIGHT": ("evidence_action_id", "visual_result"), "COMPLETE_LOAN": ("decision",),
        "COMPLETE_AUDIT": ("decision",),
    }.get(action_type, ())
    if not all(field in parameters for field in required):
        problem(422, "missing_action_parameters", "Supply the required parameters for this action.")
    if action_type == "CAPTURE_WEIGHT" and (payload.target == "INDIVIDUAL") != (payload.item_number is not None):
        problem(422, "invalid_item_selection", "Select an item for individual weight verification.")
    if action_type in {"SCAN_PACKET", "CHECK_SCALE_STATUS", "COMPLETE_AUDIT"} and payload.audit_loan_id:
        problem(422, "invalid_audit_loan", "This action is scoped to the call or audit session.")


def manual_result(conn, call, audit, link, payload, params):
    action_type = payload.action_type
    if payload.evidence_action_id:
        origin = command(conn, call, payload.evidence_action_id)
        expected = {
            "COMPARE_JEWELLERY": ("CAPTURE_JEWELLERY_IMAGE",),
            "VERIFY_HALLMARK": ("CAPTURE_JEWELLERY_IMAGE", "CAPTURE_EVIDENCE"),
            "CONFIRM_WEIGHT": ("CAPTURE_WEIGHT",),
        }[action_type]
        if (origin["audit_loan_id"] != link["id"] or origin["status"] != "COMPLETED"
                or origin["action_type"] not in expected or not origin["result"].get("evidence_id")):
            problem(409, "evidence_mismatch", "Select completed evidence for this loan and verification type.")
        if action_type == "COMPARE_JEWELLERY" and origin["parameters"].get("item_number") != payload.item_number:
            problem(409, "evidence_item_mismatch", "Select comparison evidence for this item.")
        params["evidence_id"] = origin["result"]["evidence_id"]
        if action_type == "CONFIRM_WEIGHT":
            expected = "MISMATCH" if origin["result"]["verification_result"] == "DISCREPANCY" else "MATCH"
            if payload.visual_result not in (expected, "UNCERTAIN"):
                problem(422, "measurement_result_conflict", "Confirm the measured outcome or mark it uncertain.")
            params["measurement"] = origin["result"]
    if action_type == "VERIFY_COUNT":
        jewellery = link["source"]["result"]
        declared = link["source"]["declared_piece_count"]
        recorded = len(jewellery["items"]) if jewellery else None
        params.update(declared=declared, recorded=recorded, verification_result=(
            "DISCREPANCY" if any(value != payload.count for value in (declared, recorded) if value is not None)
            else "MATCH" if recorded is not None else "UNCERTAIN"))
    if action_type == "COMPLETE_LOAN":
        if conn.execute("""
            SELECT 1 FROM remote_audit_actions WHERE audit_loan_id = %s AND status = ANY(%s)
        """, (link["id"], list(state.PENDING))).fetchone():
            problem(409, "actions_pending", "Wait for the selected loan’s pending actions to finish.")
        if payload.decision == "PASSED" and not conn.execute("""
            SELECT 1 FROM remote_audit_actions WHERE audit_loan_id = %s AND status = 'COMPLETED'
                AND action_type IN ('VERIFY_COUNT','VERIFY_HALLMARK','COMPARE_JEWELLERY','CONFIRM_WEIGHT')
        """, (link["id"],)).fetchone():
            problem(409, "verification_missing", "Record a verification result before passing this loan.")
    if action_type == "COMPLETE_AUDIT" and payload.decision == "PASSED":
        totals = conn.execute("""
            SELECT count(*) AS total, count(*) FILTER (WHERE status = 'PASSED') AS passed
            FROM remote_audit_loan_links WHERE audit_id = %s
        """, (audit["id"],)).fetchone()
        if not totals["total"] or totals["total"] != totals["passed"]:
            problem(409, "loans_unresolved", "A passed audit requires completed, passed loan verifications.")
    return params


@router.post(CALL + "/audit-actions", status_code=201)
def request_action(call_id: UUID, payload: Action, actor=Depends(principal), conn=Depends(database)):
    call = state.scope_call(conn, actor, call_id, lock=True)
    if old := permitted_idempotent_action(conn, call, payload):
        return state.public_action(old)
    call = state.scope_call(conn, actor, call_id, active=True)
    audit = state.session(conn, call, editing=True)
    state.expire_actions(conn, call)
    link = loan_link(conn, actor, audit, payload.audit_loan_id) if payload.audit_loan_id else None
    if payload.action_type in LOAN_REQUIRED and not link:
        problem(422, "audit_loan_required", "Select a loan to use this action.")
    if link and link["status"] != "IN_PROGRESS":
        problem(409, "audit_loan_closed", "This loan verification has already been completed.")
    params = payload.model_dump(mode="json", exclude_none=True,
                                exclude={"action_type", "audit_loan_id", "request_id"})
    validate_parameters(payload, params)
    if link and payload.item_number is not None:
        reference(link, "INDIVIDUAL", payload.item_number)
    if payload.action_type == "CAPTURE_WEIGHT":
        reference_g, source = reference(link, payload.target, payload.item_number)
        reading = state.latest(conn, call)["reading"]
        if not reading:
            problem(409, "weight_stale", "A fresh connected scale reading is required.")
        reading, policy, stable = state.stable_sample(conn, call, UUID(reading["reading_id"]), payload.target)
        if reading["mode"] == "NET":
            problem(409, "weight_mode_mismatch", "The stored source has no comparable net mode. Use gross mode.")
        params.update(reading=reading, stability=stable, reference_g=str(reference_g), reference_source=source,
                      tolerance_g=str(policy["tolerance_g"]))
    if payload.action_type in state.MACHINE_ACTIONS:
        already_pending = conn.execute("""
            SELECT 1 FROM remote_audit_actions WHERE call_id = %s AND status = ANY(%s)
                AND request_body - 'request_id' = %s
        """, (call_id, list(state.PENDING), state.as_json(payload.model_dump(mode="json", exclude={"request_id"})))).fetchone()
        if already_pending:
            problem(409, "action_already_pending", "An equivalent machine command is already pending.")
        action = insert_action(conn, call, audit, actor, payload, params)
        return state.public_action(action)
    result = manual_result(conn, call, audit, link, payload, dict(params))
    action = insert_action(conn, call, audit, actor, payload, params)
    completed = state.set_action_status(conn, call, action, "COMPLETED", actor, result)
    if payload.action_type == "COMPLETE_LOAN":
        conn.execute("UPDATE remote_audit_loan_links SET status = %s WHERE id = %s",
                     (payload.decision, link["id"]))
    if payload.action_type == "COMPLETE_AUDIT":
        from .audit_report import finish
        finish(conn, call, audit, actor, payload.decision, payload.notes)
    return state.public_action(completed)


@router.get(CALL + "/audit-actions")
def actions(call_id: UUID, actor=Depends(principal), conn=Depends(database)):
    call = state.scope_call(conn, actor, call_id, lock=True)
    state.expire_actions(conn, call)
    from .audit_report import authorized, visible_matches
    audit = state.session(conn, call, required=False)
    if not audit:
        return []
    authorized(conn, actor, audit["id"])
    return visible_matches(conn, actor, [
        state.public_action(row) for row in conn.execute("""
            SELECT * FROM remote_audit_actions WHERE call_id = %s ORDER BY requested_at, action_id
        """, (call_id,))
    ])


@router.get(CALL + "/pending-actions")
def pending(call_id: UUID, reservation_generation: UUID, actor=Depends(principal), conn=Depends(database)):
    call = state.scope_call(conn, actor, call_id, machine=True, active=True, lock=True,
                            generation=reservation_generation)
    state.expire_actions(conn, call)
    # The station has no access to original loan measurements or auditor observations.
    return [machine_view(row) for row in conn.execute("""
        SELECT * FROM remote_audit_actions WHERE call_id = %s AND reservation_generation = %s
            AND status = ANY(%s) AND action_type = ANY(%s) ORDER BY requested_at, action_id
    """, (call_id, reservation_generation, list(state.PENDING), list(state.MACHINE_ACTIONS)))]


def machine_view(action):
    result = {key: value for key, value in state.public_action(action).items()
              if key not in {"result", "parameters"}}
    parameters = action["parameters"]
    result["parameters"] = {key: parameters[key] for key in ("item_number", "target") if key in parameters}
    if "reading" in parameters:
        result["parameters"]["reading_id"] = parameters["reading"]["reading_id"]
    return result


@router.post(CALL + "/audit-actions/{action_id}/status")
def status(call_id: UUID, action_id: UUID, payload: Status, actor=Depends(principal), conn=Depends(database)):
    call, action = machine_command(conn, actor, call_id, action_id, payload.reservation_generation)
    old, new = action["status"], payload.status
    failure = {"error": payload.error} if new == "FAILED" else None
    if (new == "FAILED") != bool(payload.error):
        problem(422, "invalid_action_error", "Supply an error for a failed action only.")
    if old == new and action["result"] == failure:
        return machine_view(action)
    if new not in {"REQUESTED": {"RECEIVED", "FAILED"}, "RECEIVED": {"PROCESSING", "FAILED"},
                   "PROCESSING": {"FAILED"}}.get(old, set()):
        problem(409, "invalid_action_transition", "The command cannot change to this state.")
    return machine_view(state.set_action_status(conn, call, action, new, actor, failure))


def persist_measurement(conn, action, evidence, payload):
    params = action["parameters"]
    reading = params["reading"]
    reading_at = state.reading_time(reading)
    if str(payload.reading_id) != reading["reading_id"]:
        problem(409, "reading_id_conflict", "The evidence must reference the command's scale reading.")
    window = max(1, int(os.getenv("REMOTE_AUDIT_CAPTURE_WINDOW_SECONDS", "3")))
    if not timedelta(0) <= payload.captured_at - reading_at <= timedelta(seconds=window):
        problem(422, "measurement_evidence_too_old", "Capture evidence promptly for the selected scale reading.")
    weight, ref, tolerance = map(Decimal, (reading["weight_g"], params["reference_g"], params["tolerance_g"]))
    delta = weight - ref
    verdict = "MATCH" if abs(delta) <= tolerance else "DISCREPANCY"
    conn.execute("""
        INSERT INTO call_weight_evidence (action_id,evidence_id,reading_id,reading_at,weight_g,reference_g,
            reference_source,delta_g,tolerance_g,stability,verification_result)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
    """, (action["action_id"], evidence, payload.reading_id, reading_at, weight, ref,
          state.as_json(params["reference_source"]), delta, tolerance, params["stability"], verdict))
    return {"verification_result": verdict, "reading": reading, "reference_g": str(ref), "weight_g": str(weight),
            "delta_g": str(delta), "tolerance_g": str(tolerance), "reference_source": params["reference_source"],
            "stability": params["stability"], "captured_at": payload.captured_at.isoformat()}


@router.post(CALL + "/audit-actions/{action_id}/result")
def result(call_id: UUID, action_id: UUID, metadata: Annotated[str, Form(max_length=10000)],
           image: Annotated[UploadFile | None, File()] = None, actor=Depends(principal), conn=Depends(database)):
    try:
        payload = Result.model_validate_json(metadata)
    except ValidationError:
        problem(422, "invalid_result_metadata", "The result metadata is invalid.")
    # Decode before taking the reservation row lock.
    mime, content = read_media(image, "audit_image") if image else (None, None)
    if image and image.content_type != mime:
        problem(422, "evidence_mime_mismatch", "The image MIME type must match the decoded image.")
    checksum = sha256(content).hexdigest() if content else None
    if content:
        with Image.open(BytesIO(content)) as decoded:
            width, height = decoded.size
        if ((payload.width is not None and payload.width != width)
                or (payload.height is not None and payload.height != height)):
            problem(422, "evidence_dimensions_mismatch", "Evidence dimensions do not match the decoded image.")
        payload.width, payload.height = width, height
    elif any(value is not None for value in (payload.width, payload.height, payload.frame_sequence)):
        problem(422, "evidence_metadata_without_image", "Image metadata requires evidence.")
    call, action = machine_command(conn, actor, call_id, action_id, payload.reservation_generation)
    submission = {"metadata": payload.model_dump(mode="json"), "sha256": checksum}
    if action["status"] == "COMPLETED" and action["submission"] == submission:
        return machine_view(action)
    if action["status"] != "PROCESSING":
        problem(409, "action_not_processing", "The command must be processing before it can accept a result.")
    action_type = action["action_type"]
    if (action_type == "SCAN_PACKET") != (payload.recognition is not None):
        problem(422, "invalid_scan_metadata", "Packet recognition is required for packet scans only.")
    if (action_type == "CAPTURE_WEIGHT") != (payload.reading_id is not None):
        problem(422, "invalid_reading_metadata", "A reading ID is required for weight captures only.")
    if action_type == "CHECK_SCALE_STATUS":
        if image or payload.captured_at:
            problem(422, "unexpected_evidence", "Scale status does not accept an image.")
        result_data = {"scale": state.latest(conn, call)}
    else:
        if not content or not payload.captured_at or not action["requested_at"] <= payload.captured_at <= now():
            problem(422, "invalid_capture", "Upload an original image captured after the command was issued.")
        record = conn.execute("""
            INSERT INTO remote_audit_evidence (action_id,captured_at,mime_type,sha256,metadata,content)
            VALUES (%s,%s,%s,%s,%s,%s) RETURNING id
        """, (action_id, payload.captured_at, mime, checksum, state.as_json(payload), content)).fetchone()
        evidence_id = record["id"]
        result_data = {"evidence_id": str(evidence_id), "sha256": checksum,
                       "captured_at": payload.captured_at.isoformat(), "operator_name": payload.operator_name}
        if action_type == "SCAN_PACKET":
            result_data.update(scan_result(conn, action["requested_by"], payload.recognition))
        if action_type == "CAPTURE_WEIGHT":
            result_data.update(persist_measurement(conn, action, evidence_id, payload))
        event(conn, call, "audit.evidence.created", actor,
              {"action_id": str(action_id), "evidence_id": str(evidence_id)})
    completed = state.set_action_status(conn, call, action, "COMPLETED", actor, result_data, submission)
    return machine_view(completed)
