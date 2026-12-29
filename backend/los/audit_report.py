"""Versioned report snapshots and private report/evidence access."""
from base64 import b64encode
from html import escape
from pathlib import Path
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Query, Response
from weasyprint import HTML

from . import audit_state as state
from .audit_actions import Action, Decision, request_action
from .call_state import event, load, problem
from .calls import Payload, principal
from .db import database
from .remote_audit import Text, require_staff, router


class Completion(Payload):
    request_id: UUID
    decision: Decision
    notes: Text | None = None


class Amendment(Payload):
    request_id: UUID
    notes: Text


def authorized(conn, actor, audit_id):
    require_staff(actor)
    audit = conn.execute("SELECT * FROM remote_audit_sessions WHERE id = %s", (audit_id,)).fetchone()
    if not audit:
        problem(404, "audit_not_found", "Audit not found.")
    call = load(conn, actor, audit["call_id"])
    unauthorized = conn.execute("""
        SELECT 1 FROM remote_audit_loan_links r JOIN loans l ON l.id = r.loan_id
        WHERE r.audit_id = %s AND NOT EXISTS (
            SELECT 1 FROM staff_branch_access sb WHERE sb.staff_id = %s AND sb.branch_code = l.branch_code)
    """, (audit_id, actor["id"])).fetchone()
    if unauthorized:
        problem(404, "audit_not_found", "Audit not found.")
    return audit, call


def collect(conn, audit):
    call = conn.execute("""
        SELECT c.id, c.branch_id, c.station_id, c.status, c.end_reason, c.connected_at,
            b.name AS branch_name, s.name AS machine_name, u.name AS auditor_name
        FROM video_call_sessions c JOIN branches b ON b.code = c.branch_id
        JOIN stations s ON s.id = c.station_id JOIN staff u ON u.id = c.accepted_user_id
        WHERE c.id = %s
    """, (audit["call_id"],)).fetchone()
    links = conn.execute("""
        SELECT id, status, identification, source, linked_at FROM remote_audit_loan_links
        WHERE audit_id = %s ORDER BY linked_at, id
    """, (audit["id"],)).fetchall()
    actions = [state.public_action(row) for row in conn.execute("""
        SELECT * FROM remote_audit_actions WHERE audit_id = %s ORDER BY requested_at, action_id
    """, (audit["id"],))]
    evidence = conn.execute("""
        SELECT e.id, e.action_id, e.captured_at, e.received_at, e.sha256, e.mime_type, e.metadata,
            a.audit_loan_id, a.action_type
        FROM remote_audit_evidence e JOIN remote_audit_actions a ON a.action_id = e.action_id
        WHERE a.audit_id = %s ORDER BY e.captured_at, e.id
    """, (audit["id"],)).fetchall()
    for image in evidence:
        image["url"] = f"/api/v1/audits/{audit['id']}/evidence/{image['id']}"
    messages = conn.execute("""
        SELECT m.id, u.name AS sender_name, m.content, m.language, m.sent_at
        FROM call_messages m JOIN staff u ON u.id = m.sender_id
        WHERE m.call_id = %s ORDER BY m.sent_at, m.id
    """, (audit["call_id"],)).fetchall()
    timeline = conn.execute("""
        SELECT event_id, event_type, actor_type, actor_id, timestamp, metadata FROM video_call_events
        WHERE call_id = %s AND (event_type LIKE 'audit.%%' OR event_type LIKE 'call.message.%%')
        ORDER BY event_id
    """, (audit["call_id"],)).fetchall()
    return {"audit": audit, "call": call, "loans": links, "actions": actions, "evidence": evidence,
            "messages": messages, "activity": timeline}


def archive(conn, audit):
    return conn.execute("""
        INSERT INTO remote_audit_reports (audit_id, version, snapshot)
        SELECT %s, coalesce(max(version), 0) + 1, %s FROM remote_audit_reports WHERE audit_id = %s
        RETURNING version
    """, (audit["id"], state.as_json(collect(conn, audit)), audit["id"])).fetchone()["version"]


def finish(conn, call, audit, actor, decision, notes):
    state.expire_actions(conn, call, cancel=True)
    conn.execute("""
        UPDATE remote_audit_loan_links SET status = 'INCOMPLETE' WHERE audit_id = %s AND status = 'IN_PROGRESS'
    """, (audit["id"],))
    audit = conn.execute("""
        UPDATE remote_audit_sessions SET ended_at = clock_timestamp(), status = %s, remarks = %s
        WHERE id = %s RETURNING *
    """, (decision, notes, audit["id"])).fetchone()
    event(conn, call, "audit.completed", actor, {"audit_id": str(audit["id"]), "status": audit["status"]})
    archive(conn, audit)
    return audit


@router.get("/audits")
def history(loan_id: str | None = None, limit: Annotated[int, Query(ge=1, le=100)] = 50,
            actor=Depends(principal), conn=Depends(database)):
    require_staff(actor)
    from .call_state import scope
    clause, params = scope(actor)
    return conn.execute(f"""
        SELECT a.*, s.name AS machine_name, b.name AS branch_name, u.name AS auditor_name,
            (SELECT max(version) FROM remote_audit_reports WHERE audit_id = a.id) AS report_version
        FROM remote_audit_sessions a JOIN video_call_sessions c ON c.id = a.call_id
        JOIN stations s ON s.id = c.station_id JOIN branches b ON b.code = c.branch_id
        JOIN staff u ON u.id = a.auditor_id
        WHERE {clause} AND NOT EXISTS (
            SELECT 1 FROM remote_audit_loan_links r JOIN loans l ON l.id = r.loan_id
            WHERE r.audit_id = a.id AND NOT EXISTS (SELECT 1 FROM staff_branch_access sb
                WHERE sb.staff_id = %s AND sb.branch_code = l.branch_code))
            AND (%s::text IS NULL OR EXISTS (SELECT 1 FROM remote_audit_loan_links r JOIN loans l ON l.id = r.loan_id
                WHERE r.audit_id = a.id AND coalesce(l.loan_number, l.id::text) = %s))
        ORDER BY a.started_at DESC LIMIT %s
    """, (*params, actor["id"], loan_id, loan_id, limit)).fetchall()


def visible_matches(conn, actor, actions):
    branches = {row["branch_code"] for row in conn.execute(
        "SELECT branch_code FROM staff_branch_access WHERE staff_id = %s", (actor["id"],)
    )}
    for action in actions:
        result = action.get("result") or {}
        if result.get("matches"):
            result["matches"] = [match for match in result["matches"] if match["branch_code"] in branches]
            result["lookup_status"] = ("MULTIPLE_HISTORICAL_MATCHES" if len(result["matches"]) > 1
                                       else "LOAN_FOUND" if result["matches"] else "UNAUTHORIZED_BRANCH")
    return actions


@router.get("/audits/{audit_id}")
def detail(audit_id: UUID, actor=Depends(principal), conn=Depends(database)):
    audit, _ = authorized(conn, actor, audit_id)
    data = collect(conn, audit)
    data["actions"] = visible_matches(conn, actor, data["actions"])
    return {**data, "versions": conn.execute("""
        SELECT version, created_at FROM remote_audit_reports WHERE audit_id = %s ORDER BY version DESC
    """, (audit_id,)).fetchall()}


@router.post("/audits/{audit_id}/complete")
def complete(audit_id: UUID, payload: Completion, actor=Depends(principal), conn=Depends(database)):
    audit, call = authorized(conn, actor, audit_id)
    # Use the same command and idempotency ledger as the workspace.
    request_action(call["id"], Action(action_type="COMPLETE_AUDIT", **payload.model_dump()), actor, conn)
    return state.session(conn, call)


@router.post("/audits/{audit_id}/amendments", status_code=201)
def amend(audit_id: UUID, payload: Amendment, actor=Depends(principal), conn=Depends(database)):
    audit, call = authorized(conn, actor, audit_id)
    call = load(conn, actor, call["id"], lock=True)
    audit = state.session(conn, call)
    if audit["auditor_id"] != actor["id"] or audit["status"] == "IN_PROGRESS":
        problem(403, "amendment_unavailable", "Only the original auditor can amend a finished audit.")
    previous = conn.execute("""
        SELECT metadata FROM video_call_events WHERE call_id = %s AND event_type = 'audit.amended'
            AND metadata->>'request_id' = %s
    """, (call["id"], str(payload.request_id))).fetchone()
    if previous:
        if previous["metadata"]["notes"] != payload.notes:
            problem(409, "amendment_conflict", "This amendment request ID has already been used.")
        return previous["metadata"]
    version = conn.execute("SELECT coalesce(max(version), 0) + 1 AS n FROM remote_audit_reports WHERE audit_id = %s",
                           (audit_id,)).fetchone()["n"]
    metadata = {"request_id": str(payload.request_id), "notes": payload.notes,
                "audit_id": str(audit_id), "version": version}
    event(conn, call, "audit.amended", actor, metadata)
    archive(conn, audit)
    return metadata


@router.get("/audits/{audit_id}/evidence/{evidence_id}")
def evidence_file(audit_id: UUID, evidence_id: UUID, actor=Depends(principal), conn=Depends(database)):
    authorized(conn, actor, audit_id)
    row = conn.execute("""
        SELECT e.mime_type, e.content FROM remote_audit_evidence e JOIN remote_audit_actions a ON a.action_id = e.action_id
        WHERE e.id = %s AND a.audit_id = %s
    """, (evidence_id, audit_id)).fetchone()
    if not row:
        problem(404, "evidence_not_found", "Evidence not found.")
    return Response(bytes(row["content"]), media_type=row["mime_type"])


def display(value):
    return escape(str(value)) if value is not None and value != "" else "Not Recorded"


def table(entries):
    return "<table>" + "".join(
        f"<tr><th>{display(key)}</th><td>{display(value)}</td></tr>" for key, value in entries
    ) + "</table>"


def embed(mime, content):
    return f'<img src="data:{mime};base64,{b64encode(content).decode()}"/>'


def source_images(conn, source):
    from uuid import UUID
    jewellery = source["result"] or {}
    captures = [*jewellery.get("items", []), *jewellery.get("group_photos", [])]
    captures += [entry["result"] for entry in (source["pledge"], source["release"]) if entry and entry["result"]]
    for entry in captures:
        url = entry.get("photo_url", "")
        if not url.startswith("/api/v1/media/"):
            continue
        try:
            media_id = UUID(url.rsplit("/", 1)[-1])
        except ValueError:
            continue
        image = conn.execute("SELECT mime_type, content FROM private_media WHERE id = %s", (media_id,)).fetchone()
        if image:
            label = f"Original jewellery item {entry['item_number']}" if "item_number" in entry else "Original capture"
            yield f"<figure>{embed(image['mime_type'], image['content'])}<figcaption>{label} · {display(entry['captured_at'])}</figcaption></figure>"


def action_table(action):
    result = action["result"] or {}
    fields = [("Action ID", action["action_id"]), ("Requested", action["requested_at"]),
              ("Execution", action["status"]), ("Verification", result.get("verification_result", result.get("visual_result")))]
    for label, key in (
        ("Reference (g)", "reference_g"), ("Measured (g)", "weight_g"), ("Difference (g)", "delta_g"),
        ("Tolerance (g)", "tolerance_g"), ("Stability", "stability"), ("Requested reference", "reference_source"),
        ("Observed count", "count"), ("Declared count", "declared"), ("Recorded count", "recorded"),
        ("Packet ID", "packet_id"), ("Recognition", "recognition"), ("Loan lookup", "lookup_status"),
        ("Decision", "decision"), ("Remarks", "notes"), ("Error", "error"), ("Camera captured", "captured_at"),
        ("Operator (station reported)", "operator_name"), ("Evidence action", "evidence_action_id"),
    ):
        if key in result:
            fields.append((label, result[key]))
    if reading := result.get("reading"):
        fields.extend([("Reading ID", reading["reading_id"]), ("Scale timestamp", reading["reading_at"])])
    return f"<h3>{display(action['action_type'].replace('_', ' ').title())}</h3>" + table(fields)


def render(conn, data, version):
    audit, call = data["audit"], data["call"]
    heading = table([
        ("Audit ID", audit["id"]), ("Call ID", call["id"]), ("Machine", call["machine_name"]),
        ("Machine ID", call["station_id"]), ("Branch", call["branch_name"]), ("Auditor", call["auditor_name"]),
        ("Started", audit["started_at"]), ("Ended", audit["ended_at"]), ("Final audit decision", audit["status"]),
        ("Auditor remarks", audit["remarks"]), ("Report version", version),
    ])
    sections = ['<h1>EMBSYS Remote Audit Report</h1>', heading]
    for link in data["loans"]:
        source = link["source"]
        jewellery = source["result"] or {}
        sections.extend([f"<h2>Loan {display(source['loan_id'])}</h2>", table([
            ("Branch", source["branch_name"]), ("Verification decision", link["status"]),
            ("Identification", link["identification"].get("method")),
            ("Packet verification", link["identification"].get("verification_result")),
            ("Declared jewellery count", source["declared_piece_count"]),
            ("Recorded jewellery count", len(jewellery["items"]) if "items" in jewellery else None),
            ("Packet", link["identification"].get("packet_id") or ((source["pledge"] or {}).get("result") or {}).get("packet_id")),
            ("Recorded pledge tare (g)", ((source["pledge"] or {}).get("result") or {}).get("weight_g")),
            ("Recorded release tare (g)", ((source["release"] or {}).get("result") or {}).get("weight_g")),
        ])])
        sections.extend(action_table(a) for a in data["actions"] if a["audit_loan_id"] == link["id"])
        sections.extend(source_images(conn, source))
    sections.append("<h2>Call activity</h2>")
    sections.extend(action_table(a) for a in data["actions"] if a["audit_loan_id"] is None)
    sections.append("<h2>Current evidence</h2>")
    loan_numbers = {link["id"]: link["source"]["loan_id"] for link in data["loans"]}
    for evidence in data["evidence"]:
        image = conn.execute("SELECT mime_type, content FROM remote_audit_evidence WHERE id = %s",
                             (evidence["id"],)).fetchone()
        if image:
            sections.append(f"<figure>{embed(image['mime_type'], image['content'])}<figcaption>"
                            f"{display(evidence['action_type'])} · {display(evidence['captured_at'])}<br>"
                            f"Loan {display(loan_numbers[evidence['audit_loan_id']]) if evidence['audit_loan_id'] in loan_numbers else 'not selected'}<br>"
                            f"SHA-256 {display(evidence['sha256'])}</figcaption></figure>")
    sections.append("<h2>Quick chat history</h2>")
    sections.extend(table([
        ("Sender", m["sender_name"]), ("Language", m["language"]), ("Message", m["content"]),
        ("Sent", m["sent_at"]),
        *[(label, m[field]) for label, field in (("Delivered", "delivered_at"), ("Acknowledged", "acknowledged_at"))
          if m.get(field)],
    ]) for m in data["messages"])
    amendments = [e for e in data["activity"] if e["event_type"] == "audit.amended"]
    if amendments:
        sections.append("<h2>Amendments</h2>")
        sections.extend(table([("Recorded", e["timestamp"]), ("Amendment", e["metadata"]["notes"])]) for e in amendments)
    logo = embed("image/svg+xml", Path(__file__).with_name("embsys_logo.svg").read_bytes())
    css = """
      @page { size: A4; margin: 16mm 15mm; @bottom-right { content: 'Page ' counter(page); color: #526b69; } }
      body { font-family: 'Noto Sans', sans-serif; color: #172b2a; font-size: 9.5pt; }
      h1, h2, h3 { color: #15594e; break-after: avoid; }
      h2 { border-bottom: 1px solid #9ebbb3; padding-bottom: 4pt; margin-top: 20pt; }
      table { width: 100%; border-collapse: collapse; margin-bottom: 7pt; }
      tr, figure { break-inside: avoid; }
      th, td { border-bottom: 1px solid #d7e4e0; padding: 4pt 6pt; text-align: left; overflow-wrap: anywhere; }
      th { width: 27%; background: #f0f6f4; }
      header img { max-width: 30mm; max-height: 13mm; }
      figure { display: inline-block; width: 45%; margin: 6pt; vertical-align: top; overflow-wrap: anywhere; }
      figure img { width: 100%; max-height: 70mm; object-fit: contain; }
    """
    return HTML(string=f"<html><head><meta charset='utf-8'><style>{css}</style></head>"
                       f"<body><header>{logo}</header>{''.join(sections)}</body></html>").write_pdf()


@router.get("/audits/{audit_id}/report.pdf")
def report(audit_id: UUID, version: Annotated[int | None, Query(ge=1)] = None, download: bool = False,
           actor=Depends(principal), conn=Depends(database)):
    audit, _ = authorized(conn, actor, audit_id)
    stored = conn.execute("""
        SELECT version, snapshot FROM remote_audit_reports WHERE audit_id = %s
            AND (%s::int IS NULL OR version = %s) ORDER BY version DESC LIMIT 1
    """, (audit_id, version, version)).fetchone()
    if stored is None and version is not None:
        problem(404, "report_version_not_found", "Report version not found.")
    data = stored["snapshot"] if stored else collect(conn, audit)
    # Serialize provisional snapshots so their identifier types match archived snapshots.
    from fastapi.encoders import jsonable_encoder
    pdf = render(conn, jsonable_encoder(data), stored["version"] if stored else "Draft")
    disposition = "attachment" if download else "inline"
    return Response(pdf, media_type="application/pdf", headers={
        "Content-Disposition": f'{disposition}; filename="embsys-audit-{audit_id}.pdf"',
    })
