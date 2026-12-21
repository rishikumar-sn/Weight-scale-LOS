"""Report history and loan-wide selection of the most complete station PDF."""
from io import BytesIO
import re
from urllib.parse import urlsplit
from uuid import UUID

from pypdf import PdfReader
from pypdf.errors import PyPdfError
from psycopg.types.json import Jsonb

STAGES = {"capture_jewellery": "jewellery", "pledge": "pledge", "release": "release"}
STAGE_RANK = {stage: rank for rank, stage in enumerate(STAGES.values())}
VIDEO_PATH = re.compile(r"/reports/station-jobs/([0-9a-fA-F-]{36})/videos/([A-Za-z][A-Za-z0-9_-]{0,63})")
REPORT_STAGE_ORDER = "CASE r.report_stage WHEN 'release' THEN 3 WHEN 'pledge' THEN 2 ELSE 1 END DESC"
# A delayed sender can render a later stage from an earlier job. For equal
# coverage, use the originating job's completion order before its local revision.
LOAN_VIDEO_ORDER = """cardinality(v.capture_ids) DESC NULLS LAST,
    CASE WHEN v.job_id IS NOT NULL THEN j.completed_at END DESC NULLS LAST,
    CASE WHEN v.job_id IS NOT NULL THEN r.job_id END,
    CASE WHEN v.job_id IS NOT NULL THEN r.report_revision END DESC"""


def page_video_links(page):
    annotations = page.get("/Annots")
    if annotations is None:
        return
    for reference in annotations.get_object():
        annotation = reference.get_object()
        action = annotation.get("/A")
        if annotation.get("/Subtype") != "/Link" or action is None:
            continue
        action = action.get_object()
        if action.get("/S") == "/URI":
            try:
                match = VIDEO_PATH.fullmatch(urlsplit(str(action.get("/URI", ""))).path)
                if match:
                    yield (str(UUID(match[1])), match[2]), annotation.get("/Rect")
            except ValueError:
                continue


def pdf_video_refs(content):
    """Read station URI annotations and confirm the PDF can be opened."""
    reader = PdfReader(BytesIO(content))
    if reader.is_encrypted or not reader.pages:
        raise ValueError("Encrypted or empty station PDF")
    return {reference for page in reader.pages for reference, _ in page_video_links(page)}


PDF_ERRORS = (PyPdfError, OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError, AttributeError, IndexError)


def stored_video_refs(conn, loan_id):
    return {(str(row["job_id"]), row["video_field"]): row["stage"]
            for row in conn.execute(f"""
                SELECT v.job_id, v.video_field,
                       CASE j.operation WHEN 'capture_jewellery' THEN 'jewellery' ELSE j.operation END AS stage
                FROM station_videos v JOIN station_jobs j ON j.id = v.job_id WHERE v.loan_id = %s
                UNION ALL
                (SELECT DISTINCT ON (v.job_id) v.job_id, 'loan_video', r.report_stage
                 FROM loan_capture_videos v JOIN station_report_revisions r USING (job_id, report_revision)
                 JOIN station_jobs j ON j.id = r.job_id
                 WHERE r.loan_id = %s
                 ORDER BY v.job_id, {REPORT_STAGE_ORDER}, {LOAN_VIDEO_ORDER})
            """, (loan_id, loan_id)).fetchall()}


def refs_json(refs):
    return [{"job_id": job_id, "video": field} for job_id, field in sorted(refs)]


def initial_report(conn, job, url, digest):
    media_id = UUID(url.rsplit("/", 1)[-1])
    loan_id = int(job["loan_id"])
    stage = STAGES[job["operation"]]
    available = stored_video_refs(conn, loan_id)
    refs = set()
    if available:
        content = conn.execute("SELECT content FROM private_media WHERE id = %s", (media_id,)).fetchone()["content"]
        try:
            refs = pdf_video_refs(content) & available.keys()
        except PDF_ERRORS:
            # Preserve the original PDF validation on /result.
            pass
    conn.execute("""
        INSERT INTO station_report_revisions
            (job_id, loan_id, report_revision, report_stage, media_id, report_video_refs, submission_digest)
        VALUES (%s, %s, 1, %s, %s, %s, %s)
    """, (job["job_id"], loan_id, stage, media_id, Jsonb(refs_json(refs)), digest))


def latest_report(conn, loan_id):
    return conn.execute(f"""
        SELECT r.job_id, r.report_revision, r.report_stage, r.report_video_refs, r.media_id, r.uploaded_at,
               '/api/v1/media/' || r.media_id::text AS station_pdf_url
        FROM station_report_revisions r JOIN station_jobs j ON j.id = r.job_id
        LEFT JOIN loan_capture_videos v USING (job_id, report_revision)
        WHERE r.loan_id = %s
        ORDER BY {REPORT_STAGE_ORDER}, {LOAN_VIDEO_ORDER},
                 jsonb_array_length(r.report_video_refs) DESC, r.uploaded_at DESC, r.job_id, r.report_revision DESC
        LIMIT 1
    """, (loan_id,)).fetchone()
