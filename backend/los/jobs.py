import hashlib
import json
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, ValidationError, field_validator
from psycopg.types.json import Jsonb
from starlette.concurrency import run_in_threadpool

from .auth import station
from .db import database
from .media import media_hash, save_media
from .report_revisions import initial_report

router = APIRouter(prefix="/station", tags=["Station"])
JEWELLERY = "capture_jewellery"
PLEDGE = "pledge"
RELEASE = "release"
RESULT_TABLES = {JEWELLERY: "jewellery_results", PLEDGE: "pledge_results", RELEASE: "release_results"}
RESET_PENDING = "(j.status = 'cancelled' AND j.acknowledged_at IS NOT NULL AND j.station_reset_at IS NULL)"
STATION_OCCUPIED = f"(j.status IN ('queued','acknowledged') OR {RESET_PENDING})"
JOB_FIELDS = f"""
    j.id AS job_id, j.loan_id::text AS loan_id, coalesce(l.loan_number, j.loan_id::text) AS los_loan_id,
    l.declared_piece_count,
    j.station_id, j.operation, j.status, j.created_at, j.acknowledged_at, j.completed_at,
    j.cancelled_at, j.station_reset_at, {RESET_PENDING} AS reset_pending
"""
FILE_KEY = Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")]
WEIGHT = Annotated[float, Field(strict=True, ge=0, le=1_000_000, allow_inf_nan=False)]
CAPTURE_TIME = Annotated[AwareDatetime, Field(strict=True)]
PACKET_IN_USE = {
    "code": "packet_in_use",
    "message": "This packet belongs to another active loan. Replace it and recapture the pledge tare.",
}


class Item(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    item_number: Annotated[int, Field(strict=True, ge=1, le=999)]
    jewellery_type: Annotated[str, Field(min_length=1, max_length=120)]
    weight_g: WEIGHT
    captured_at: CAPTURE_TIME
    photo: FILE_KEY


class GroupPhoto(BaseModel):
    model_config = ConfigDict(extra="forbid")
    captured_at: CAPTURE_TIME
    combined_weight_g: WEIGHT | None = None
    photo: FILE_KEY


class JewellerySubmission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    synthetic: Annotated[bool, Field(strict=True)]
    items: Annotated[list[Item], Field(min_length=1, max_length=999)]
    group_photos: Annotated[list[GroupPhoto], Field(min_length=1, max_length=20)]
    station_pdf: FILE_KEY


PACKET_VALUE = Annotated[str, StringConstraints(min_length=1, max_length=160)]


class TareSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    confirmed: Annotated[bool, Field(strict=True)]
    verification_result: PACKET_VALUE
    verification_message: Annotated[str, Field(min_length=1, max_length=500)] | None = None
    weight_g: WEIGHT
    captured_at: CAPTURE_TIME
    packet_id: PACKET_VALUE
    barcode: PACKET_VALUE | None = None
    printed_packet_number: PACKET_VALUE | None = None
    qr_code: PACKET_VALUE | None = None
    photo: FILE_KEY
    station_pdf: FILE_KEY | None = None

    @field_validator("barcode", "printed_packet_number", "qr_code", mode="before")
    @classmethod
    def empty_reading_is_missing(cls, value):
        return None if isinstance(value, str) and not value.strip() else value


class PacketCheck(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    packet_id: PACKET_VALUE


def check_pledge_packet(conn, loan_id, packet_id, *, claim=False):
    if "\x00" in packet_id:
        raise HTTPException(422, "Pledge packet numbers cannot contain null characters.")
    if claim:
        # The next query sees any pledge committed while waiting for this packet lock.
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"pledge-packet:{packet_id}",))
    if conn.execute("""
        SELECT 1
        FROM pledge_results r
        JOIN station_jobs j ON j.id = r.job_id
        JOIN loans l ON l.id = j.loan_id
        WHERE l.status = 'active' AND l.id <> %s AND j.status = 'completed'
          AND r.manifest->>'packet_id' = %s
        LIMIT 1
    """, (loan_id, packet_id)).fetchone():
        raise HTTPException(409, PACKET_IN_USE)


def original_pledge(conn, loan_id):
    return conn.execute("""
        SELECT j.station_id, r.manifest->>'packet_id' AS expected_packet_number
        FROM station_jobs j JOIN pledge_results r ON r.job_id = j.id
        WHERE j.loan_id = %s AND j.operation = %s AND j.status = 'completed'
    """, (loan_id, PLEDGE)).fetchone()


def with_release_packet(conn, job):
    if job and job["operation"] == RELEASE:
        pledge = original_pledge(conn, job["loan_id"])
        job["expected_packet_number"] = pledge["expected_packet_number"] if pledge else None
    return job


def job_for_loan(conn, loan_id, operation):
    job = conn.execute(f"""
        SELECT {JOB_FIELDS} FROM station_jobs j JOIN loans l ON l.id = j.loan_id
        WHERE j.loan_id = %s AND j.operation = %s AND j.status <> 'cancelled'
    """, (loan_id, operation)).fetchone()
    return with_release_packet(conn, job)


def loan_job_details(conn, loan_id):
    return conn.execute(f"""
        WITH current_jobs AS (
            SELECT DISTINCT ON (operation) *
            FROM station_jobs WHERE loan_id = %s
            ORDER BY operation, (status = 'cancelled'), cancelled_at DESC NULLS LAST
        )
        SELECT {JOB_FIELDS}, l.status AS loan_status, l.closed_by, l.closed_at, closer.name AS closed_by_name,
            CASE WHEN j.operation = 'release' THEN (
                SELECT p.manifest->>'packet_id'
                FROM station_jobs pledge JOIN pledge_results p ON p.job_id = pledge.id
                WHERE pledge.loan_id = j.loan_id AND pledge.operation = 'pledge' AND pledge.status = 'completed'
            ) END AS expected_packet_number,
            CASE j.operation
                WHEN 'capture_jewellery' THEN (SELECT r.manifest FROM jewellery_results r WHERE r.job_id = j.id)
                WHEN 'pledge' THEN (SELECT p.manifest FROM pledge_results p WHERE p.job_id = j.id)
                WHEN 'release' THEN (SELECT t.manifest FROM release_results t WHERE t.job_id = j.id)
            END AS result, (
                SELECT jsonb_agg(jsonb_build_object(
                    'id', e.id, 'status', e.status, 'occurred_at', e.occurred_at,
                    'operator_name', s.name, 'station_id', e.station_id
                ) ORDER BY e.id)
                FROM station_jobs attempt JOIN job_events e ON e.job_id = attempt.id
                LEFT JOIN staff s ON s.id = e.staff_id
                WHERE attempt.loan_id = j.loan_id AND attempt.operation = j.operation
            ) AS history
        FROM current_jobs j JOIN loans l ON l.id = j.loan_id
        LEFT JOIN staff closer ON closer.id = l.closed_by
    """, (loan_id,)).fetchall()


def station_assignment(conn, station_id):
    return conn.execute(f"""
        SELECT {JOB_FIELDS} FROM station_jobs j JOIN loans l ON l.id = j.loan_id
        WHERE j.station_id = %s AND {STATION_OCCUPIED}
    """, (station_id,)).fetchone()


def station_job(conn, station_id, job_id):
    job = conn.execute(f"""
        SELECT {JOB_FIELDS} FROM station_jobs j JOIN loans l ON l.id = j.loan_id
        WHERE j.id = %s AND j.station_id = %s FOR UPDATE OF j
    """, (job_id, station_id)).fetchone()
    if job is None:
        raise HTTPException(404, "Station job not found.")
    return with_release_packet(conn, job)


def lock_station(conn, station_id):
    return conn.execute("SELECT enabled, branch_code FROM stations WHERE id = %s FOR UPDATE", (station_id,)).fetchone()


def event(conn, job_id, status, *, staff_id=None, station_id=None):
    conn.execute("INSERT INTO job_events (job_id, status, staff_id, station_id) VALUES (%s,%s,%s,%s)",
                 (job_id, status, staff_id, station_id))


def loan_job_for_update(conn, loan_id, job_id):
    job = conn.execute(f"""
        SELECT {JOB_FIELDS} FROM station_jobs j JOIN loans l ON l.id = j.loan_id
        WHERE j.id = %s AND j.loan_id = %s FOR UPDATE OF j
    """, (job_id, loan_id)).fetchone()
    if job is None:
        raise HTTPException(404, "Capture request not found for this loan.")
    return with_release_packet(conn, job)


def cancel_loan_job(conn, loan_id, job_id, staff_id):
    job = loan_job_for_update(conn, loan_id, job_id)
    if job["status"] == "completed":
        if job["operation"] == JEWELLERY:
            raise HTTPException(409, "This jewellery request already has captured evidence.")
        raise HTTPException(409, "This tare request already has verified evidence.")
    reused = job["status"] == "cancelled"
    if not reused:
        timestamps = conn.execute("""
            UPDATE station_jobs SET status = 'cancelled', cancelled_at = clock_timestamp()
            WHERE id = %s RETURNING cancelled_at
        """, (job_id,)).fetchone()
        event(conn, job_id, "cancelled", staff_id=staff_id)
        job.update(timestamps, status="cancelled", reset_pending=job["acknowledged_at"] is not None)
    conn.commit()
    return {"job": job, "reused": reused}


@router.post("/check-in")
def check_in(machine=Depends(station), conn=Depends(database)):
    row = conn.execute(
        """UPDATE stations SET last_seen_at = now() FROM branches
           WHERE stations.id = %s AND branches.code = stations.branch_code
           RETURNING last_seen_at, stations.branch_code, timezone""", (machine["id"],)
    ).fetchone()
    assignment = with_release_packet(conn, station_assignment(conn, machine["id"]))
    cancellation = assignment if assignment and assignment["reset_pending"] else None
    conn.commit()
    return {
        "station_id": machine["id"], "branch_code": row["branch_code"],
        "timezone": row["timezone"], "last_seen_at": row["last_seen_at"],
        "job": None if cancellation else assignment, "cancellation": cancellation,
    }


@router.post("/jobs/{job_id}/acknowledge")
def acknowledge(job_id: UUID, machine=Depends(station), conn=Depends(database)):
    job = station_job(conn, machine["id"], job_id)
    if job["status"] == "queued":
        timestamps = conn.execute("""
            UPDATE station_jobs SET status = 'acknowledged', acknowledged_at = now()
            WHERE id = %s RETURNING acknowledged_at
        """, (job_id,)).fetchone()
        event(conn, job_id, "acknowledged", station_id=machine["id"])
        job.update(timestamps, status="acknowledged")
    conn.commit()
    return {"job": job}


def record_station_reset(conn, job, *, staff_id=None):
    if job["status"] != "cancelled":
        raise HTTPException(409, "This job has not been cancelled.")
    if job["reset_pending"]:
        timestamps = conn.execute("""
            UPDATE station_jobs SET station_reset_at = clock_timestamp()
            WHERE id = %s RETURNING station_reset_at
        """, (job["job_id"],)).fetchone()
        if staff_id is None:
            event(conn, job["job_id"], "station_reset", station_id=job["station_id"])
        else:
            event(conn, job["job_id"], "station_reset_confirmed", staff_id=staff_id)
        job.update(timestamps, reset_pending=False)
    conn.commit()
    return {"job": job}


@router.post("/jobs/{job_id}/acknowledge-cancellation")
def acknowledge_cancellation(job_id: UUID, machine=Depends(station), conn=Depends(database)):
    return record_station_reset(conn, station_job(conn, machine["id"], job_id))


@router.post("/jobs/{job_id}/check-pledge-packet")
def check_packet(job_id: UUID, payload: PacketCheck, machine=Depends(station), conn=Depends(database)):
    job = station_job(conn, machine["id"], job_id)
    if job["status"] == "cancelled":
        raise HTTPException(410, "This job was cancelled.")
    if job["operation"] != PLEDGE or job["status"] != "acknowledged":
        raise HTTPException(409, "Packet checks require an acknowledged pledge job.")
    check_pledge_packet(conn, job["loan_id"], payload.packet_id)
    return {"available": True}


def parse_manifest(model, raw):
    try:
        return model.model_validate_json(raw)
    except ValidationError as exc:
        detail = "; ".join(
            f"{'.'.join(map(str, error['loc'])) or 'manifest'}: {error['msg']}"
            for error in exc.errors(include_input=False, include_url=False)[:5]
        )
        raise HTTPException(422, detail) from exc


def jewellery_manifest(job, raw):
    submission = parse_manifest(JewellerySubmission, raw)
    items = sorted(submission.items, key=lambda item: item.item_number)
    if [item.item_number for item in items] != list(range(1, job["declared_piece_count"] + 1)):
        raise HTTPException(422, "Item numbers must cover 1 through the declared piece count exactly once.")
    photos = {item.photo: "item_photo" for item in items}
    photos.update({group.photo: "group_photo" for group in submission.group_photos})
    photos[submission.station_pdf] = "station_pdf"
    if len(photos) != len(items) + len(submission.group_photos) + 1:
        raise HTTPException(422, "Supply exactly one distinct file for every manifest reference.")
    submission.items = items
    return submission.model_dump(mode="json"), photos


def tare_manifest(operation, raw):
    submission = parse_manifest(TareSubmission, raw)
    if not submission.confirmed:
        raise HTTPException(422, f"Confirm the {operation} tare before uploading it.")
    readings = {
        status: value for status, value in (
            ("BARCODE_ONLY", submission.barcode),
            ("OCR_ONLY", submission.printed_packet_number),
            ("QR_ONLY", submission.qr_code),
        ) if value is not None
    }
    packet_fields = (submission.packet_id, submission.verification_message or "", *readings.values())
    if any("\x00" in value for value in packet_fields):
        raise HTTPException(422, f"{operation.title()} packet fields cannot contain null characters.")
    if not readings or any(value != submission.packet_id for value in readings.values()):
        raise HTTPException(422, "Supply at least one recognized identifier. All readings must agree with the packet number.")
    expected_status = "MATCH" if len(readings) > 1 else next(iter(readings))
    if submission.verification_result != expected_status:
        raise HTTPException(422, "Verification result does not agree with the supplied packet readings.")

    manifest = submission.model_dump(mode="json")
    if submission.qr_code is None:
        # Preserve the submission digest for replays from existing stations.
        manifest.pop("qr_code")
    files = {submission.photo: f"{operation}_photo"}
    if submission.station_pdf is None:
        # Keep the original digest for replays of photo-only tare submissions.
        manifest.pop("station_pdf")
    else:
        if submission.station_pdf == submission.photo:
            raise HTTPException(422, "Supply exactly one distinct file for every manifest reference.")
        files[submission.station_pdf] = "station_pdf"
    return manifest, files


def activate_pledged_loan(conn, loan_id):
    activated = conn.execute("""
        UPDATE loans l SET status = 'active'
        WHERE l.id = %s AND l.status = 'draft' AND EXISTS (
            SELECT 1 FROM station_jobs j JOIN jewellery_results r ON r.job_id = j.id
            WHERE j.loan_id = l.id AND j.operation = %s AND j.status = 'completed'
        )
    """, (loan_id, JEWELLERY))
    if activated.rowcount != 1:
        raise HTTPException(409, "Pledge completion requires a draft with completed jewellery capture.")


def record_submission(conn, machine, job_id, form):
    fields = dict(form)
    if len(fields) != len(form.multi_items()):
        raise HTTPException(422, "Each multipart field must appear once.")
    job = station_job(conn, machine["id"], job_id)
    if job["status"] == "cancelled":
        raise HTTPException(410, "This job was cancelled.")
    operation = job["operation"]
    table = RESULT_TABLES.get(operation)
    if table is None:
        raise HTTPException(409, "This operation does not accept results.")
    if job["status"] == "queued":
        raise HTTPException(409, "Acknowledge the job before submitting results.")

    raw = fields.pop("manifest", "")
    if operation == JEWELLERY:
        manifest, files = jewellery_manifest(job, raw)
    else:
        manifest, files = tare_manifest(operation, raw)
    if fields.keys() != files.keys():
        raise HTTPException(422, "Supply exactly one distinct file for every manifest reference.")
    hashes = {key: media_hash(fields[key], kind) for key, kind in files.items()}
    fingerprint = hashlib.sha256(json.dumps([manifest, hashes], sort_keys=True).encode()).hexdigest()
    if job["status"] == "completed":
        previous = conn.execute(
            f"SELECT submission_digest FROM {table} WHERE job_id = %s", (job_id,)
        ).fetchone()
        if previous["submission_digest"] != fingerprint:
            raise HTTPException(409, "This job already has a different completed submission.")
        conn.commit()
        return {"job": job, "duplicate": True}

    if operation == PLEDGE:
        check_pledge_packet(conn, job["loan_id"], manifest["packet_id"], claim=True)
    elif operation == RELEASE:
        if manifest["packet_id"] != job["expected_packet_number"]:
            raise HTTPException(422, "Release packet number does not match the original pledge packet number.")
        loan = conn.execute("SELECT status FROM loans WHERE id = %s", (job["loan_id"],)).fetchone()
        if loan["status"] != "active":
            raise HTTPException(409, "Release tare requires an active loan.")

    urls = {
        key: save_media(conn, int(job["loan_id"]), job_id, kind, fields[key])
        for key, kind in files.items()
    }
    if operation == JEWELLERY:
        for record in manifest["items"] + manifest["group_photos"]:
            record["photo_field"] = record.pop("photo")
            record["photo_url"] = urls[record["photo_field"]]
    else:
        manifest["photo_field"] = manifest.pop("photo")
        manifest["photo_url"] = urls[manifest["photo_field"]]
    if "station_pdf" in manifest:
        manifest["station_pdf_url"] = urls[manifest.pop("station_pdf")]
    conn.execute(f"INSERT INTO {table} VALUES (%s, %s, %s)", (job_id, fingerprint, Jsonb(manifest)))
    if "station_pdf_url" in manifest:
        initial_report(conn, job, manifest["station_pdf_url"], fingerprint)
    if operation == PLEDGE:
        activate_pledged_loan(conn, int(job["loan_id"]))
    timestamps = conn.execute("""
        UPDATE station_jobs SET status = 'completed', completed_at = now()
        WHERE id = %s RETURNING completed_at
    """, (job_id,)).fetchone()
    event(conn, job_id, "completed", station_id=machine["id"])
    conn.commit()
    job.update(timestamps, status="completed")
    return {"job": job, "duplicate": False}


@router.post("/jobs/{job_id}/result")
async def complete(job_id: UUID, request: Request, machine=Depends(station), conn=Depends(database)):
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "multipart/form-data":
        raise HTTPException(415, "Use multipart/form-data.")
    owned = await run_in_threadpool(
        lambda: conn.execute("SELECT status FROM station_jobs WHERE id = %s AND station_id = %s",
                             (job_id, machine["id"])).fetchone()
    )
    if owned is None:
        raise HTTPException(404, "Station job not found.")
    if owned["status"] == "cancelled":
        raise HTTPException(410, "This job was cancelled.")
    async with request.form(max_files=1020, max_fields=1, max_part_size=1024 * 1024) as form:
        return await run_in_threadpool(record_submission, conn, machine, job_id, form)
