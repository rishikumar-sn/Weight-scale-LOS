from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, File, Form, HTTPException, Path, Query, Request, Response, UploadFile
from pydantic import BaseModel, Field, StrictBool

from .auth import branch_admin, staff
from .db import database
from .jobs import (
    JEWELLERY, PLEDGE, RELEASE, RESET_PENDING, STATION_OCCUPIED, cancel_loan_job,
    event, job_for_loan, loan_job_details, loan_job_for_update, original_pledge,
    record_station_reset, station_assignment,
)
from .loan_report import render_loan_report
from .machine_operations import call_in_progress, lock_station
from .media import save_media
from .report_images import report_preview
from .report_revisions import latest_report
from .station_videos import current_loan_video, loan_videos

router = APIRouter(tags=["Loan workspace"])
LOAN_FIELDS = """
    coalesce(l.loan_number, l.id::text) AS loan_id, l.customer_name, l.declared_piece_count, l.status, l.created_at,
    b.code AS branch_code, b.name AS branch_name, b.timezone
"""


LoanID = Annotated[str, Path(pattern=r"^([0-9]{8}|[A-Za-z0-9_-]{1,32}-[0-9]{2}-[0-9]{6})$")]


def visible_loan(conn, staff_id, loan_id, *, lock=False):
    closure_fields = ", l.closed_by, l.closed_at" if lock else ""
    lock_clause = "FOR UPDATE OF l" if lock else ""
    legacy_id = int(loan_id) if loan_id.isdecimal() else None
    loan = conn.execute(f"""
        SELECT l.id AS record_id, {LOAN_FIELDS}{closure_fields}
        FROM loans l JOIN branches b ON b.code = l.branch_code
        JOIN staff_branch_access sb ON sb.branch_code = l.branch_code
        WHERE (l.loan_number = %s OR (l.loan_number IS NULL AND l.id = %s))
            AND sb.staff_id = %s {lock_clause}
    """, (loan_id, legacy_id, staff_id)).fetchone()
    if loan is None:
        raise HTTPException(404, "Loan not found.")
    return loan


def station_view(row):
    last_seen = row["last_seen_at"]
    return {
        **row,
        "online": bool(last_seen and last_seen >= datetime.now(UTC) - timedelta(seconds=60)),
    }


@router.get("/branches")
def branches(actor=Depends(staff), conn=Depends(database)):
    return conn.execute("""
        SELECT b.* FROM branches b JOIN staff_branch_access sb ON sb.branch_code = b.code
        WHERE sb.staff_id = %s ORDER BY b.district_group NULLS LAST, b.name, b.code
    """, (actor["id"],)).fetchall()


@router.get("/stations")
def stations(actor=Depends(staff), conn=Depends(database)):
    rows = conn.execute(f"""
        SELECT s.id, s.name, s.serial_number, s.branch_code, s.enabled, s.last_seen_at, b.name AS branch_name,
            b.timezone, j.id AS job_id, j.status AS job_status,
            j.operation AS job_operation, coalesce(l.loan_number, j.loan_id::text) AS loan_id, {RESET_PENDING} AS reset_pending
        FROM stations s
        JOIN branches b ON b.code = s.branch_code
        JOIN staff_branch_access sb ON sb.branch_code = s.branch_code
        LEFT JOIN station_jobs j ON j.station_id = s.id AND {STATION_OCCUPIED}
        LEFT JOIN loans l ON l.id = j.loan_id
        WHERE sb.staff_id = %s AND (s.enabled OR %s) ORDER BY s.id
    """, (actor["id"], actor["role"] == "super_admin")).fetchall()
    return [station_view(row) for row in rows]


@router.get("/loans")
def list_loans(q: Annotated[str, Query(max_length=160)] = "",
               before: Annotated[int, Query(ge=10000000, le=99999999)] = 99999999,
               limit: Annotated[int, Query(ge=1, le=100)] = 30,
               status: Literal["active"] | None = None,
               branch_code: Annotated[str | None, Query(max_length=32)] = None,
               active_only: bool = False,
               actor=Depends(staff), conn=Depends(database)):
    q = q.strip()
    rows = conn.execute(f"""
        SELECT l.id AS record_id, {LOAN_FIELDS}, j.status AS job_status, (r.manifest->>'synthetic')::boolean AS synthetic,
            p.manifest->>'packet_id' AS pledge_packet_number
        FROM loans l JOIN branches b ON b.code = l.branch_code
        JOIN staff_branch_access sb ON sb.branch_code = l.branch_code
        LEFT JOIN LATERAL (
            SELECT id, status FROM station_jobs
            WHERE loan_id = l.id AND operation = %s
            ORDER BY (status = 'cancelled'), cancelled_at DESC NULLS LAST
            LIMIT 1
        ) j ON true
        LEFT JOIN jewellery_results r ON r.job_id = j.id
        LEFT JOIN station_jobs pledge ON pledge.loan_id = l.id AND pledge.operation = %s AND pledge.status = 'completed'
        LEFT JOIN pledge_results p ON p.job_id = pledge.id
        WHERE sb.staff_id = %s AND l.id <= %s
            AND (%s::text IS NULL OR l.branch_code = %s)
            AND (NOT %s OR l.status = 'active') AND
            CASE WHEN %s THEN l.status = 'active' AND (%s = '' OR upper(coalesce(l.loan_number, l.id::text)) = upper(%s) OR p.manifest->>'packet_id' = %s)
            ELSE strpos(lower(concat_ws(' ',coalesce(l.loan_number,l.id::text),l.customer_name,b.code,b.name,l.status)), lower(%s)) > 0 END
        ORDER BY l.id DESC LIMIT %s
    """, (JEWELLERY, PLEDGE, actor["id"], before, branch_code, branch_code, active_only, status == "active", q, q, q, q, limit + 1)).fetchall()
    result = {
        "loans": [{key: value for key, value in row.items() if key != "record_id"} for row in rows[:limit]],
        "next_before": rows[limit]["record_id"] if len(rows) > limit else None,
    }
    if status is None:
        result["counts"] = conn.execute("""
            SELECT count(*) AS registered, count(*) FILTER (WHERE l.status = 'active') AS active
            FROM staff_branch_access sb JOIN loans l ON l.branch_code = sb.branch_code
            WHERE sb.staff_id = %s AND (%s::text IS NULL OR l.branch_code = %s)
        """, (actor["id"], branch_code, branch_code)).fetchone()
    return result


@router.post("/loans", status_code=201)
def create_loan(branch_code: Annotated[str, Form(min_length=1, max_length=32)],
                customer_name: Annotated[str, Form(min_length=1, max_length=120)],
                declared_piece_count: Annotated[int, Form(ge=1, le=999)],
                customer_photo: Annotated[UploadFile | None, File()] = None,
                actor=Depends(branch_admin), conn=Depends(database)):
    customer_name = customer_name.strip()
    if not customer_name or not customer_name.isprintable():
        raise HTTPException(422, "Enter a valid customer name.")
    branch = conn.execute("""
        SELECT extract(year FROM (transaction_timestamp() AT TIME ZONE b.timezone))::int AS loan_year
        FROM staff_branches sb JOIN branches b ON b.code = sb.branch_code
        WHERE sb.staff_id = %s AND b.code = %s
    """, (actor["id"], branch_code)).fetchone()
    if branch is None:
        raise HTTPException(403, "Branch access is required.")
    year = branch["loan_year"]
    counter = conn.execute("""
        INSERT INTO branch_loan_counters (branch_code, loan_year, last_number)
        VALUES (%s, %s, 1)
        ON CONFLICT (branch_code, loan_year) DO UPDATE
        SET last_number = branch_loan_counters.last_number + 1
        WHERE branch_loan_counters.last_number < 999999
        RETURNING last_number
    """, (branch_code, year)).fetchone()
    if counter is None:
        raise HTTPException(409, "This branch has reached its loan number limit for the year.")
    loan_number = f"{branch_code}-{year % 100:02d}-{counter['last_number']:06d}"
    loan = conn.execute("""
        INSERT INTO loans (branch_code, customer_name, declared_piece_count, created_by, loan_number)
        VALUES (%s, %s, %s, %s, %s) RETURNING id
    """, (branch_code, customer_name, declared_piece_count, actor["id"], loan_number)).fetchone()
    if customer_photo is not None:
        save_media(conn, loan["id"], None, "customer_photo", customer_photo)
    created = visible_loan(conn, actor["id"], loan_number)
    created.pop("record_id")
    conn.commit()
    return created


@router.get("/loans/{loan_id}")
def get_loan(loan_id: LoanID, actor=Depends(staff), conn=Depends(database)):
    loan = visible_loan(conn, actor["id"], loan_id)
    return loan_details(conn, loan)


def loan_details(conn, loan):
    loan_id = loan.pop("record_id")
    station_report = latest_report(conn, loan_id)
    closure = None
    entries = {}
    for row in loan_job_details(conn, loan_id):
        loan["status"] = row.pop("loan_status")
        closed_by = row.pop("closed_by")
        closed_at = row.pop("closed_at")
        closed_by_name = row.pop("closed_by_name")
        if closed_at:
            closure = {"closed_by": closed_by, "closed_by_name": closed_by_name, "closed_at": closed_at}
        if row["operation"] != RELEASE:
            row.pop("expected_packet_number")
        entry = {"result": row.pop("result"), "history": row.pop("history") or [], "job": row}
        entries[row["operation"]] = entry
    photo = conn.execute("SELECT id FROM private_media WHERE loan_id = %s AND kind = 'customer_photo'",
                         (loan_id,)).fetchone()
    pledge = entries.get(PLEDGE)
    release = entries.get(RELEASE)
    videos = loan_videos(conn, loan_id)
    for operation, entry in entries.items():
        if result := entry["result"]:
            captures = result["items"] + result["group_photos"] if operation == JEWELLERY else [result]
            for capture in captures:
                if video := videos.get(capture["photo_url"]):
                    capture["video"] = video
    pledge_time = tare_capture_time(pledge)
    release_time = tare_capture_time(release)
    return {
        **loan,
        "customer_photo_url": f"/api/v1/media/{photo['id']}" if photo else None,
        **entries.get(JEWELLERY, {"job": None, "history": [], "result": None}),
        "station_report": station_report,
        "loan_video": current_loan_video(conn, loan_id),
        "pledge": pledge,
        "release": release,
        "tare_timing": {
            "pledge_captured_at": pledge_time,
            "release_captured_at": release_time,
            "elapsed_seconds": int((release_time - pledge_time).total_seconds())
            if pledge_time and release_time else None,
        },
        "closure": closure,
    }


def tare_capture_time(entry):
    if entry and entry["job"]["status"] == "completed" and entry["result"]:
        return datetime.fromisoformat(entry["result"]["captured_at"]).astimezone(UTC)
    return None


@router.get("/loans/{loan_id}/report.pdf")
def loan_report(loan_id: LoanID, request: Request, download: bool = False, actor=Depends(staff), conn=Depends(database)):
    loan = visible_loan(conn, actor["id"], loan_id)
    record_id = loan["record_id"]
    details = loan_details(conn, loan)
    pdf = render_loan_report(conn, record_id, details, base_url=str(request.base_url))
    disposition = "attachment" if download else "inline"
    return Response(pdf, media_type="application/pdf", headers={
        "Content-Disposition": f'{disposition}; filename="EMBSYS-LOS-{loan_id}.pdf"',
    })


class StationSelection(BaseModel):
    station_id: Annotated[str, Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")]


@router.post("/loans/{loan_id}/capture-jewellery")
def start_jewellery(loan_id: LoanID, payload: StationSelection | None = None,
                    actor=Depends(branch_admin), conn=Depends(database)):
    return start_job(conn, actor, loan_id, JEWELLERY, payload.station_id if payload else None)


@router.post("/loans/{loan_id}/capture-pledge-tare")
def start_pledge(loan_id: LoanID, actor=Depends(branch_admin), conn=Depends(database)):
    return start_job(conn, actor, loan_id, PLEDGE)


@router.post("/loans/{loan_id}/capture-release-tare")
def start_release(loan_id: LoanID, actor=Depends(branch_admin), conn=Depends(database)):
    return start_job(conn, actor, loan_id, RELEASE)


@router.post("/loans/{loan_id}/jobs/{job_id}/cancel")
def cancel_capture(loan_id: LoanID, job_id: UUID, actor=Depends(branch_admin), conn=Depends(database)):
    loan = visible_loan(conn, actor["id"], loan_id)
    return cancel_loan_job(conn, loan["record_id"], job_id, actor["id"])


class Confirmation(BaseModel):
    confirmed: StrictBool


@router.post("/loans/{loan_id}/jobs/{job_id}/confirm-station-idle")
def confirm_station_idle(loan_id: LoanID, job_id: UUID, payload: Confirmation,
                         actor=Depends(branch_admin), conn=Depends(database)):
    loan = visible_loan(conn, actor["id"], loan_id)
    if not payload.confirmed:
        raise HTTPException(422, "Confirm that the station has returned to idle.")
    job = loan_job_for_update(conn, loan["record_id"], job_id)
    return record_station_reset(conn, job, staff_id=actor["id"])


@router.post("/loans/{loan_id}/close")
def close_loan(loan_id: LoanID, payload: Confirmation, actor=Depends(branch_admin), conn=Depends(database)):
    loan = visible_loan(conn, actor["id"], loan_id, lock=True)
    if not payload.confirmed:
        raise HTTPException(422, "Confirm loan closure.")
    reused = loan["status"] == "closed" and loan["closed_at"] is not None
    if not reused:
        if loan["status"] != "active":
            raise HTTPException(409, "Only an active loan can be closed.")
        verified = conn.execute("""
            SELECT 1 FROM station_jobs j JOIN release_results r ON r.job_id = j.id
            WHERE j.loan_id = %s AND j.operation = %s AND j.status = 'completed'
        """, (loan["record_id"], RELEASE)).fetchone()
        if not verified:
            raise HTTPException(409, "Verified release tare is required before closing the loan.")
        loan.update(conn.execute("""
            UPDATE loans SET status = 'closed', closed_by = %s, closed_at = clock_timestamp()
            WHERE id = %s RETURNING closed_by, closed_at
        """, (actor["id"], loan["record_id"])).fetchone())
    closer = conn.execute("SELECT name FROM staff WHERE id = %s", (loan["closed_by"],)).fetchone()
    conn.commit()
    closure = {"closed_by": loan["closed_by"], "closed_by_name": closer["name"], "closed_at": loan["closed_at"]}
    return {"loan_id": loan["loan_id"], "status": "closed", "closure": closure, "reused": reused}


def start_job(conn, actor, loan_id, operation, selected_station=None):
    loan = visible_loan(conn, actor["id"], loan_id, lock=True)
    record_id = loan["record_id"]
    existing = job_for_loan(conn, record_id, operation)
    if existing:
        if selected_station and existing["station_id"] != selected_station:
            raise HTTPException(409, "This loan is already assigned to another station.")
        return {"job": existing, "reused": True}
    if operation == JEWELLERY and conn.execute(f"""
        SELECT 1 FROM station_jobs j WHERE j.loan_id = %s AND j.operation = %s AND {RESET_PENDING}
    """, (record_id, operation)).fetchone():
        raise HTTPException(409, "The station is resetting after the cancelled jewellery capture.")
    if operation == RELEASE:
        if loan["status"] != "active":
            raise HTTPException(409, "Release tare requires an active loan.")
        station = original_pledge(conn, record_id)
        if station is None or not station["expected_packet_number"]:
            raise HTTPException(409, "Verified pledge evidence is required before starting release tare.")
        station_id = station["station_id"]
    elif loan["status"] != "draft":
        raise HTTPException(409, "Capture requires a draft loan.")
    elif operation == PLEDGE:
        jewellery = job_for_loan(conn, record_id, JEWELLERY)
        if jewellery is None or jewellery["status"] != "completed":
            raise HTTPException(409, "Complete jewellery capture before starting pledge tare.")
        station_id = jewellery["station_id"]
    elif selected_station:
        station = conn.execute("""
            SELECT id FROM stations WHERE id = %s AND branch_code = %s AND enabled
        """, (selected_station, loan["branch_code"])).fetchone()
        if station is None:
            raise HTTPException(404, "Station not found for this branch.")
        station_id = station["id"]
    else:
        registered = conn.execute("""
            SELECT id FROM stations WHERE branch_code = %s AND enabled ORDER BY id LIMIT 2
        """, (loan["branch_code"],)).fetchall()
        if not registered:
            raise HTTPException(409, "This branch has no registered capture station.")
        if len(registered) > 1:
            raise HTTPException(409, "Choose a capture station for this branch.")
        station_id = registered[0]["id"]
    station = lock_station(conn, station_id)
    if not station or not station["enabled"]:
        message = "The original pledge station is disabled." if operation == RELEASE else "The capture station is disabled."
        raise HTTPException(409, message)
    if station["branch_code"] != loan["branch_code"]:
        raise HTTPException(409, "This capture station belongs to another branch.")
    if call_in_progress(conn, station_id):
        raise HTTPException(409, "The station is reserved for a video call or awaiting call cleanup.")
    busy = station_assignment(conn, station_id)
    if busy:
        if busy["reset_pending"]:
            raise HTTPException(409, f"The station is resetting after cancellation for loan {busy['los_loan_id']}.")
        raise HTTPException(409, f"The station is busy with loan {busy['los_loan_id']}.")
    job_id = uuid4()
    conn.execute("""
        INSERT INTO station_jobs (id, loan_id, station_id, operation, status, initiated_by)
        VALUES (%s, %s, %s, %s, 'queued', %s)
    """, (job_id, record_id, station_id, operation, actor["id"]))
    event(conn, job_id, "queued", staff_id=actor["id"])
    job = job_for_loan(conn, record_id, operation)
    conn.commit()
    return {"job": job, "reused": False}


@router.get("/media/{media_id}")
def private_media(media_id: UUID, preview: bool = False, actor=Depends(staff), conn=Depends(database)):
    row = conn.execute("""
        SELECT m.content, m.mime_type, m.kind, coalesce(l.loan_number, l.id::text) AS loan_id, m.job_id FROM private_media m
        JOIN loans l ON l.id = m.loan_id JOIN staff_branch_access sb ON sb.branch_code = l.branch_code
        WHERE m.id = %s AND sb.staff_id = %s
    """, (media_id, actor["id"])).fetchone()
    if row is None:
        raise HTTPException(404, "Evidence not found.")
    if preview and row["kind"] == "item_photo":
        report = conn.execute("""
            SELECT pdf.id, (item->>'item_number')::int AS item_number
            FROM jewellery_results r
            JOIN private_media pdf ON pdf.job_id = r.job_id AND pdf.kind = 'station_pdf'
                AND '/api/v1/media/' || pdf.id::text = r.manifest->>'station_pdf_url'
            CROSS JOIN LATERAL jsonb_array_elements(r.manifest->'items') AS item
            WHERE r.job_id = %s AND item->>'photo_url' = %s
        """, (row["job_id"], f"/api/v1/media/{media_id}")).fetchone()
        if report:
            closeup = report_preview(report["id"], report["item_number"])
            if closeup:
                mime, data = closeup
                return Response(data, media_type=mime)
    headers = {}
    if row["kind"] == "station_pdf":
        headers["Content-Disposition"] = f'attachment; filename="station-{row["loan_id"]}.pdf"'
    return Response(row["content"], media_type=row["mime_type"], headers=headers)
