"""Delayed station evidence uploads and authenticated capture video access."""
import hashlib
import json
import re
from html import escape
from io import BytesIO
from typing import Annotated, Literal
from uuid import UUID, uuid4

import av
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, RootModel, StringConstraints
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from .auth import staff, station
from .db import database
from .jobs import FILE_KEY, JEWELLERY, RESULT_TABLES, parse_manifest, station_job
from .media import read_media
from .report_revisions import (
    LOAN_VIDEO_ORDER, PDF_ERRORS, REPORT_STAGE_ORDER, STAGES, STAGE_RANK,
    pdf_video_refs, refs_json, stored_video_refs,
)

router = APIRouter(prefix="/station", tags=["Station"])
browser = APIRouter(tags=["Loan evidence"])
VIDEO_LIMITS = {"webm": 200_000, "avi": 500_000}
VIDEO_MIME = {"webm": "video/webm", "avi": "video/x-msvideo"}
CAPTURE_ID = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,160}$")]


class VideoEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    capture_id: CAPTURE_ID
    photo: FILE_KEY
    video: FILE_KEY
    format: Literal["webm", "avi"] = "avi"


class VideoRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    job_id: UUID
    video: FILE_KEY


class ReportSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    report_revision: Annotated[int, Field(strict=True, ge=2, le=2_147_483_647)]
    report_stage: Literal["jewellery", "pledge", "release"]


class VideoSubmission(ReportSubmission):
    job_id: UUID
    station_pdf: FILE_KEY
    videos: Annotated[list[VideoEntry], Field(min_length=1, max_length=100)]
    report_video_refs: Annotated[list[VideoRef], Field(max_length=1021)]


class LoanVideoEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    video: Literal["loan_video"]
    format: Literal["webm"]
    scope: Literal["loan"]
    capture_ids: Annotated[list[CAPTURE_ID], Field(min_length=1)]


class LoanVideoSubmission(ReportSubmission):
    job_id: UUID | None = None
    video_scope: Literal["loan"]
    station_pdf: Literal["station_report"]
    videos: Annotated[list[LoanVideoEntry], Field(min_length=1, max_length=1)]
    report_video_refs: Annotated[list[VideoRef], Field(min_length=1, max_length=1)] | None = None


class VideoManifest(RootModel[LoanVideoSubmission | VideoSubmission]):
    pass


def ebml_size(data, offset):
    """Read the size of a WebM element, including the unknown-size marker."""
    if offset >= len(data) or not data[offset]:
        raise ValueError("Missing EBML element size")
    length = 9 - data[offset].bit_length()
    end = offset + length
    if end > len(data):
        raise ValueError("Truncated EBML element size")
    mask = (1 << (7 * length)) - 1
    size = int.from_bytes(data[offset:end], "big") & mask
    return (None if size == mask else size), end


def valid_webm_header(data):
    if not data.startswith(b"\x1a\x45\xdf\xa3"):
        return False
    try:
        header_size, start = ebml_size(data, 4)
        if header_size is None or start + header_size > len(data):
            return False
        header_end = start + header_size
        doc_type = data.find(b"\x42\x82", start, header_end)
        if doc_type < 0:
            return False
        doc_size, doc_start = ebml_size(data, doc_type + 2)
        if doc_size != 4 or doc_start + doc_size > header_end or data[doc_start:doc_start + doc_size] != b"webm":
            return False
        segment = data.find(b"\x18\x53\x80\x67", header_end)
        if segment < 0:
            return False
        segment_size, segment_start = ebml_size(data, segment + 4)
        return segment_size is None or segment_start + segment_size <= len(data)
    except ValueError:
        return False


def video_bytes(upload, format):
    if not isinstance(upload, UploadFile):
        raise HTTPException(422, "A video file is required for every video entry.")
    limit = VIDEO_LIMITS[format]
    if upload.size is not None and upload.size >= limit:
        raise HTTPException(413, f"{format.upper()} recordings must be smaller than {limit} bytes.")
    upload.file.seek(0)
    data = upload.file.read(limit)
    if len(data) >= limit:
        raise HTTPException(413, f"{format.upper()} recordings must be smaller than {limit} bytes.")
    # Require the WebM EBML DocType or a real AVI RIFF container before opening it.
    if format == "webm":
        valid_header = valid_webm_header(data)
    else:
        valid_header = (data.startswith(b"RIFF") and data[8:12] == b"AVI "
                        and len(data) >= 12 and int.from_bytes(data[4:8], "little") + 8 <= len(data))
    if not valid_header:
        raise HTTPException(422, f"Invalid {format.upper()} video container.")
    try:
        with av.open(BytesIO(data), format="matroska" if format == "webm" else "avi") as container:
            streams = container.streams.video
            if len(streams) != 1 or len(container.streams) != 1:
                raise ValueError("Expected one video stream")
            stream = streams[0]
            if format == "webm" and getattr(stream.codec_context.codec, "id", None) != av.codec.Codec("av1", "r").id:
                raise ValueError("Expected AV1")
            if not 0 < stream.width * stream.height <= 24_000_000:
                raise ValueError("Invalid video dimensions")
            stream.codec_context.thread_count = 2
            decoded = False
            for packet in container.demux(stream):
                if packet.is_corrupt:
                    raise ValueError("Corrupt video packet")
                if not decoded:
                    frames = packet.decode()
                    if any(frame.is_corrupt for frame in frames):
                        raise ValueError("Corrupt video frame")
                    decoded = bool(frames)
            if not decoded:
                raise ValueError("Empty recording")
    except (av.error.FFmpegError, ValueError, OSError, OverflowError) as exc:
        raise HTTPException(422, f"The {format.upper()} recording could not be decoded.") from exc
    return data


def photo_associations(operation, result):
    """Resolve original multipart names, including canonical names of pre-migration captures."""
    if operation == JEWELLERY:
        entries = [(item, f"item_{item['item_number']}") for item in result["items"]]
        entries.extend((group, f"group_{index}") for index, group in enumerate(result["group_photos"], 1))
    else:
        entries = [(result, f"{operation}_photo")]
    return {record.get("photo_field", canonical): UUID(record["photo_url"].rsplit("/", 1)[-1])
            for record, canonical in entries}


def record_video_submission(conn, machine, job_id, form):
    fields = dict(form)
    if len(fields) != len(form.multi_items()):
        raise HTTPException(422, "Each multipart field must appear once.")
    raw = fields.pop("manifest", None)
    if not isinstance(raw, str):
        raise HTTPException(422, "Supply a JSON manifest text field.")
    submission = parse_manifest(VideoManifest, raw).root
    if submission.job_id is not None and submission.job_id != job_id:
        raise HTTPException(422, "Manifest job ID does not match the requested job.")
    job = station_job(conn, machine["id"], job_id)
    if job["status"] != "completed":
        raise HTTPException(409, "Video updates require a completed capture job.")
    loan_id = int(job["loan_id"])
    operation = job["operation"]
    revision = submission.report_revision
    stage = submission.report_stage
    cumulative = isinstance(submission, LoanVideoSubmission)
    names = {entry.video for entry in submission.videos}
    if (len(names) != len(submission.videos) or submission.station_pdf in names
            or fields.keys() != names | {submission.station_pdf}):
        raise HTTPException(422, "Supply exactly one distinct file for every manifest reference.")
    new_refs = {(str(job_id), name) for name in names}
    declared = submission.report_video_refs
    refs = new_refs if declared is None else {(str(ref.job_id), ref.video) for ref in declared}
    if declared is not None and (len(refs) != len(declared) or not new_refs <= refs):
        raise HTTPException(422, "Report references must be distinct and include all submitted videos.")
    report_upload = fields[submission.station_pdf]
    if cumulative:
        entry = submission.videos[0]
        if len(set(entry.capture_ids)) != len(entry.capture_ids):
            raise HTTPException(422, "Capture IDs must be distinct.")
        upload = fields["loan_video"]
        if (not isinstance(upload, UploadFile) or upload.filename != "loan_video.webm"
                or upload.content_type != "video/webm"):
            raise HTTPException(422, "Upload loan_video.webm as video/webm.")
        if not isinstance(report_upload, UploadFile) or report_upload.content_type != "application/pdf":
            raise HTTPException(422, "Upload the station report as application/pdf.")
    _, pdf = read_media(report_upload, "station_pdf")
    try:
        pdf_refs = pdf_video_refs(pdf)
    except PDF_ERRORS as exc:
        raise HTTPException(422, "The updated station report could not be opened.") from exc
    extra_refs = pdf_refs - refs
    if extra_refs and (cumulative or any(field != "loan_video" for _, field in extra_refs)):
        raise HTTPException(422, "The report links to undeclared video references.")
    clips = {entry.video: video_bytes(fields[entry.video], entry.format) for entry in submission.videos}
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in clips.items()}
    manifest = submission.model_dump(mode="json")
    manifest["job_id"] = str(job_id)
    manifest["videos"].sort(key=lambda entry: entry["video"])
    manifest["report_video_refs"] = refs_json(refs)
    fingerprint = hashlib.sha256(json.dumps([manifest, hashes, hashlib.sha256(pdf).hexdigest()], sort_keys=True).encode()).hexdigest()
    ack = {"job_id": job_id, "accepted": True, "report_revision": revision}
    previous = conn.execute("""
        SELECT submission_digest FROM station_report_revisions WHERE job_id = %s AND report_revision = %s
    """, (job_id, revision)).fetchone()
    if previous:
        if previous["submission_digest"] != fingerprint:
            raise HTTPException(409, "This report revision already has a different submission.")
        conn.commit()
        return ack
    completed_stages = {STAGES[row["operation"]] for row in conn.execute(
        "SELECT operation FROM station_jobs WHERE loan_id = %s AND status = 'completed'", (loan_id,)).fetchall()}
    if stage not in completed_stages or STAGE_RANK[stage] < STAGE_RANK[STAGES[operation]]:
        raise HTTPException(409, "The reported loan stage does not match completed capture jobs.")
    if not cumulative:
        latest = conn.execute("""
            SELECT coalesce(max(report_revision), 1) AS revision
            FROM station_report_revisions WHERE job_id = %s
        """, (job_id,)).fetchone()["revision"]
        if revision <= latest:
            raise HTTPException(409, "This report revision is older than an accepted revision.")
        available = stored_video_refs(conn, loan_id) | {ref: STAGES[operation] for ref in new_refs}
        if any(ref not in available or STAGE_RANK[available[ref]] > STAGE_RANK[stage] for ref in refs | extra_refs):
            raise HTTPException(422, "Report references must identify delivered videos from this loan and report stage.")
        save_capture_videos(conn, job_id, loan_id, operation, submission.videos, clips, hashes)
    media_id = save_evidence(conn, job_id, loan_id, "station_pdf", "application/pdf", pdf)
    conn.execute("""
        INSERT INTO station_report_revisions (job_id, loan_id, report_revision, report_stage, media_id,
                                              report_video_refs, submission_digest)
        VALUES (%s,%s,%s,%s,%s,%s,%s)
    """, (job_id, loan_id, revision, stage, media_id, Jsonb(refs_json(refs | extra_refs)), fingerprint))
    if cumulative:
        data = clips["loan_video"]
        video_id = save_evidence(conn, job_id, loan_id, "station_video", "video/webm", data)
        conn.execute("""
            INSERT INTO loan_capture_videos (job_id, report_revision, media_id, capture_ids, size_bytes)
            VALUES (%s, %s, %s, %s, %s)
        """, (job_id, revision, video_id, submission.videos[0].capture_ids, len(data)))
    conn.commit()
    return ack


def save_evidence(conn, job_id, loan_id, kind, mime, content):
    media_id = uuid4()
    conn.execute("""
        INSERT INTO private_media (id, loan_id, job_id, kind, mime_type, content)
        VALUES (%s, %s, %s, %s, %s, %s)
    """, (media_id, loan_id, job_id, kind, mime, content))
    return media_id


def save_capture_videos(conn, job_id, loan_id, operation, entries, clips, hashes):
    result = conn.execute(f"SELECT manifest FROM {RESULT_TABLES[operation]} WHERE job_id = %s",
                          (job_id,)).fetchone()["manifest"]
    photos = photo_associations(operation, result)
    if len({entry.capture_id for entry in entries}) != len(entries):
        raise HTTPException(422, "Capture IDs must be distinct.")
    if any(entry.photo not in photos or entry.video != entry.photo + "_video" for entry in entries):
        raise HTTPException(422, "Every recording must reference a photo from this job.")
    for entry in entries:
        previous = conn.execute("""
            SELECT capture_id, photo_field, video_field, format, content_digest FROM station_videos
            WHERE job_id = %s AND (video_field = %s OR capture_id = %s OR photo_media_id = %s)
        """, (job_id, entry.video, entry.capture_id, photos[entry.photo])).fetchall()
        expected = dict(capture_id=entry.capture_id, photo_field=entry.photo, video_field=entry.video,
                        format=entry.format, content_digest=hashes[entry.video])
        if previous:
            if previous != [expected]:
                raise HTTPException(409, "A different recording already exists for this capture.")
            continue
        data = clips[entry.video]
        media_id = save_evidence(conn, job_id, loan_id, "station_video", VIDEO_MIME[entry.format], data)
        conn.execute("""
            INSERT INTO station_videos (job_id, loan_id, capture_id, photo_field, video_field, photo_media_id,
                                        media_id, format, size_bytes, content_digest)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """, (job_id, loan_id, entry.capture_id, entry.photo, entry.video, photos[entry.photo], media_id,
              entry.format, len(data), hashes[entry.video]))


@router.post("/jobs/{job_id}/video-result")
async def video_result(job_id: UUID, request: Request, machine=Depends(station), conn=Depends(database)):
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "multipart/form-data":
        raise HTTPException(415, "Use multipart/form-data.")
    owned = await run_in_threadpool(lambda: conn.execute(
        "SELECT status FROM station_jobs WHERE id = %s AND station_id = %s", (job_id, machine["id"])).fetchone())
    if owned is None:
        raise HTTPException(404, "Station job not found.")
    if owned["status"] != "completed":
        raise HTTPException(409, "Video updates require a completed capture job.")
    async with request.form(max_files=101, max_fields=1, max_part_size=1024 * 1024) as form:
        return await run_in_threadpool(record_video_submission, conn, machine, job_id, form)


def video_url(job_id, field):
    return f"/reports/station-jobs/{job_id}/videos/{field}"


def current_loan_video(conn, loan_id):
    video = conn.execute(f"""
        SELECT r.job_id, r.report_revision, r.report_stage, v.capture_ids, v.size_bytes
        FROM loan_capture_videos v JOIN station_report_revisions r USING (job_id, report_revision)
        JOIN station_jobs j ON j.id = r.job_id
        WHERE r.loan_id = %s
        ORDER BY {REPORT_STAGE_ORDER}, {LOAN_VIDEO_ORDER}
        LIMIT 1
    """, (loan_id,)).fetchone()
    if video:
        url = video_url(video["job_id"], "loan_video")
        video.update(format="webm", url=url, download_url=url + "?download=true", media_url=url + "?media=true")
    return video


def loan_videos(conn, loan_id):
    rows = conn.execute("""
        SELECT job_id, capture_id, photo_field, video_field, photo_media_id, format, size_bytes, uploaded_at
        FROM station_videos WHERE loan_id = %s ORDER BY uploaded_at, video_field
    """, (loan_id,)).fetchall()
    videos = {}
    for row in rows:
        photo_url = f"/api/v1/media/{row.pop('photo_media_id')}"
        row["url"] = video_url(row["job_id"], row["video_field"])
        row["download_url"] = row["url"] + "?download=true"
        row["media_url"] = row["url"] + "?media=true"
        videos[photo_url] = row
    return videos


@browser.get("/reports/station-jobs/{job_id}/videos/{video_field}")
def capture_video(job_id: UUID, video_field: FILE_KEY, request: Request, download: bool = False,
                  media: bool = False, actor=Depends(staff), conn=Depends(database)):
    if video_field == "loan_video":
        row = conn.execute(f"""
            SELECT 'webm' AS format, m.content, m.mime_type
            FROM loan_capture_videos v JOIN station_report_revisions r USING (job_id, report_revision)
            JOIN station_jobs j ON j.id = r.job_id
            JOIN private_media m ON m.id = v.media_id JOIN loans l ON l.id = r.loan_id
            JOIN staff_branch_access sb ON sb.branch_code = l.branch_code
            WHERE r.job_id = %s AND sb.staff_id = %s
            ORDER BY {REPORT_STAGE_ORDER}, {LOAN_VIDEO_ORDER}
            LIMIT 1
        """, (job_id, actor["id"])).fetchone()
    else:
        row = conn.execute("""
            SELECT v.format, m.content, m.mime_type FROM station_videos v
            JOIN private_media m ON m.id = v.media_id JOIN loans l ON l.id = v.loan_id
            JOIN staff_branch_access sb ON sb.branch_code = l.branch_code
            WHERE v.job_id = %s AND v.video_field = %s AND sb.staff_id = %s
        """, (job_id, video_field, actor["id"])).fetchone()
    if row is None:
        raise HTTPException(404, "Recording not found.")
    headers = {"Cache-Control": "private, no-store"}
    if download or media:
        data = row["content"]
        headers["Content-Disposition"] = f'{"attachment" if download else "inline"}; filename="{video_field}.{row["format"]}"'
        headers["Accept-Ranges"] = "bytes"
        range_header = request.headers.get("range")
        if range_header:
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header)
            if match and (match[1] or match[2]) and len(match[1]) <= 10 and len(match[2]) <= 10:
                start = int(match[1]) if match[1] else max(0, len(data) - int(match[2]))
                end = min(int(match[2]), len(data) - 1) if match[1] and match[2] else len(data) - 1
                if 0 <= start <= end:
                    headers["Content-Range"] = f"bytes {start}-{end}/{len(data)}"
                    return Response(data[start:end + 1], 206, headers, row["mime_type"])
            return Response(status_code=416, headers=headers | {"Content-Range": f"bytes */{len(data)}"})
        return Response(data, media_type=row["mime_type"], headers=headers)
    url = video_url(job_id, video_field)
    player = (f'<video controls preload="metadata" width="640" src="{url}?media=true"></video>'
              if row["format"] == "webm" else '<p>Legacy AVI recording. Download it to play in a compatible video player.</p>')
    title = "Loan capture video" if video_field == "loan_video" else f"Capture recording · {escape(video_field)}"
    return HTMLResponse(
        f'<!doctype html><html lang="en"><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width, initial-scale=1"><title>{title}</title>'
        f'<h1>{title}</h1>{player}<p><a href="{url}?download=true">Download video</a></p></html>',
        headers=headers,
    )
