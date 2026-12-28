"""Match audited packets against existing pledge records and loan visibility."""
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, Query
from pydantic import Field, StringConstraints

from . import audit_state as state
from .call_state import event, problem
from .calls import Payload, principal
from .db import database
from .loans import list_loans, loan_details, visible_loan
from .remote_audit import CALL, router

Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160, pattern=r"^[^\x00]+$")]


class Recognition(Payload):
    barcode: Identifier | None = None
    printed_packet_number: Identifier | None = None
    qr_code: Identifier | None = None
    image_quality: Literal["CLEAR", "BLURRED"] = "CLEAR"
    packet_count: int = Field(ge=0, le=999, strict=True)


class Link(Payload):
    loan_id: str = Field(pattern=r"^([0-9]{8}|[A-Za-z0-9_-]{1,32}-[0-9]{2}-[0-9]{6})$")
    scan_action_id: UUID | None = None
    packet_id: Identifier | None = None

    @property
    def method(self):
        return "SCAN" if self.scan_action_id else "MANUAL_PACKET" if self.packet_id else "LOAN_SEARCH"


def packet_matches(conn, auditor_id, packet):
    rows = conn.execute("""
        SELECT coalesce(l.loan_number, l.id::text) AS loan_id, l.status, l.branch_code,
            EXISTS (SELECT 1 FROM staff_branch_access sb
                    WHERE sb.branch_code = l.branch_code AND sb.staff_id = %s) AS visible
        FROM pledge_results p JOIN station_jobs j ON j.id = p.job_id
        JOIN loans l ON l.id = j.loan_id
        WHERE j.operation = 'pledge' AND j.status = 'completed' AND p.manifest->>'packet_id' = %s
        ORDER BY l.id DESC
    """, (auditor_id, packet)).fetchall()
    visible = [{key: value for key, value in row.items() if key != "visible"} for row in rows if row["visible"]]
    outcome = ("MULTIPLE_HISTORICAL_MATCHES" if len(visible) > 1 else "LOAN_FOUND" if visible
               else "UNAUTHORIZED_BRANCH" if rows else "NO_LOAN")
    return {"lookup_status": outcome, "matches": visible}


def scan_result(conn, auditor_id, recognition):
    values = {name: value for name, value in (
        ("BARCODE_ONLY", recognition.barcode), ("OCR_ONLY", recognition.printed_packet_number),
        ("QR_ONLY", recognition.qr_code),
    ) if value}
    packet = None
    if recognition.packet_count > 1:
        result = "MULTIPLE_PACKETS"
    elif recognition.image_quality == "BLURRED":
        result = "BLURRED_IMAGE"
    elif recognition.packet_count == 0:
        result = "NO_PACKET"
    elif not values:
        result = "UNRECOGNIZED_IDENTIFIER"
    elif len(set(values.values())) != 1:
        result = "IDENTIFIER_MISMATCH"
    else:
        result = "MATCH" if len(values) > 1 else next(iter(values))
        packet = next(iter(values.values()))
    return {
        "verification_result": result, "packet_id": packet, "recognition": recognition.model_dump(),
        **(packet_matches(conn, auditor_id, packet) if packet else {"lookup_status": None, "matches": []}),
    }


@router.get(CALL + "/audit-loans/search")
def search(call_id: UUID, q: Annotated[str, Query(min_length=1, max_length=160)], packet: bool = False,
           actor=Depends(principal), conn=Depends(database)):
    call = state.scope_call(conn, actor, call_id)
    state.session(conn, call)
    if packet:
        return packet_matches(conn, actor["id"], q.strip())
    loans = list_loans(q=q, before=99999999, limit=30, status=None, branch_code=None, active_only=False,
                       actor=actor, conn=conn)
    return {"matches": loans["loans"]}


def source_details(conn, loan):
    details = loan_details(conn, dict(loan))
    return {key: details[key] for key in (
        "loan_id", "status", "branch_code", "branch_name", "declared_piece_count",
        "result", "pledge", "release", "tare_timing", "station_report",
    )}


@router.post(CALL + "/audit-loans", status_code=201)
def link(call_id: UUID, payload: Link, actor=Depends(principal), conn=Depends(database)):
    call = state.scope_call(conn, actor, call_id, active=True, lock=True)
    audit = state.session(conn, call, editing=True)
    loan = visible_loan(conn, actor["id"], payload.loan_id)
    if payload.scan_action_id and payload.packet_id:
        problem(422, "ambiguous_identification", "Use a scan or manual packet entry.")
    identification = {"method": payload.method, "packet_id": payload.packet_id}
    if payload.scan_action_id:
        row = conn.execute("""
            SELECT result FROM remote_audit_actions WHERE action_id = %s AND audit_id = %s
                AND action_type = 'SCAN_PACKET' AND status = 'COMPLETED'
        """, (payload.scan_action_id, audit["id"])).fetchone()
        if not row or not row["result"].get("packet_id"):
            problem(409, "scan_unresolved", "Use an unambiguous scan or resolve this manually.")
        identification = {key: value for key, value in row["result"].items() if key != "matches"}
        identification.update(method="SCAN", scan_action_id=str(payload.scan_action_id))
    if identification["packet_id"]:
        matches = packet_matches(conn, actor["id"], identification["packet_id"])["matches"]
        if not any(match["loan_id"] == loan["loan_id"] for match in matches):
            problem(409, "packet_loan_mismatch", "The selected loan does not have this packet identifier.")
    existing = conn.execute("SELECT * FROM remote_audit_loan_links WHERE audit_id = %s AND loan_id = %s",
                            (audit["id"], loan["record_id"])).fetchone()
    if existing:
        return existing
    record = conn.execute("""
        INSERT INTO remote_audit_loan_links (audit_id, loan_id, identification, source)
        VALUES (%s, %s, %s, %s) RETURNING *
    """, (audit["id"], loan["record_id"], state.as_json(identification),
          state.as_json(source_details(conn, loan)))).fetchone()
    event(conn, call, "audit.loan.identified", actor, {"audit_id": str(audit["id"]), "audit_loan_id": str(record["id"])})
    return record


def loan_link(conn, actor, audit, link_id):
    row = conn.execute("""
        SELECT r.* FROM remote_audit_loan_links r JOIN loans l ON l.id = r.loan_id
        JOIN staff_branch_access sb ON sb.branch_code = l.branch_code
        WHERE r.audit_id = %s AND r.id = %s AND sb.staff_id = %s
    """, (audit["id"], link_id, actor["id"])).fetchone()
    if not row:
        problem(404, "audit_loan_not_found", "Loan verification not found.")
    return row


def reference(link, target, item_number):
    source = link["source"]
    jewellery = source["result"] or {}
    record, kind, field = None, None, "weight_g"
    if target == "INDIVIDUAL":
        record = next((item for item in jewellery.get("items", []) if item["item_number"] == item_number), None)
        kind = "ORIGINAL_JEWELLERY_ITEM"
    elif target == "COMBINED":
        field = "combined_weight_g"
        record = max((group for group in jewellery.get("group_photos", []) if group.get(field) is not None),
                     key=lambda group: group["captured_at"], default=None)
        kind = "ORIGINAL_JEWELLERY_GROUP"
    elif target == "EMPTY_PACKET":
        record = (source["pledge"] or {}).get("result")
        kind = "ORIGINAL_PLEDGE_TARE"
    if not record or record.get(field) is None:
        problem(409, "reference_unavailable", "No comparable stored measurement exists for this target.")
    return Decimal(str(record[field])), {
        "type": kind, "loan_id": source["loan_id"], "item_number": item_number,
        "captured_at": record["captured_at"], "photo_url": record["photo_url"],
    }
