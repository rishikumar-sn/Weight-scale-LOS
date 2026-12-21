from base64 import b64encode
from datetime import datetime
from html import escape
from io import BytesIO
from math import isfinite
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from PIL import Image, ImageOps
from pypdf import PdfReader, PdfWriter
from pypdf.annotations import Link
from weasyprint import HTML

from .report_revisions import PDF_ERRORS, page_video_links
from .station_videos import video_url


REPORT_STYLES = """
    @page {
        size: A4;
        margin: 15mm 16mm;
        @bottom-right { content: "LOS summary · " counter(page); color: #526581; font-size: 9pt; }
    }
    body { color: #172947; font: 11pt "Noto Sans", sans-serif; margin: 0; overflow-wrap: anywhere; }
    header { color: #fff; background: #123265; padding: 14pt 18pt; }
    header p, h1 { margin: 0; }
    h1 { margin-top: 4pt; font-size: 22pt; }
    h2 { margin: 0 0 6pt; font-size: 13pt; color: #164d98; }
    section { padding: 11pt 0; border-bottom: 1px solid #dce5f2; break-inside: avoid; }
    section p { margin: 4pt 0; }
    strong { font-weight: 600; }
    .photo { display: block; margin-top: 7pt; }
    .group-photo, .tare-photo { width: 100%; height: auto; object-fit: contain; object-position: left center; }
    .group-photo { max-height: 118mm; }
    .tare-photo { max-height: 74mm; }
    .customer-photo { float: right; max-height: 30mm; max-width: 32mm; margin-left: 12pt; }
    .customer { display: flow-root; }
"""

STATUS_LABELS = {"queued": "Queued", "acknowledged": "In capture", "cancelled": "Cancelled"}


def media_content(conn, loan_id, kind, *, job_id=None, url=None):
    row = conn.execute("""
        SELECT content FROM private_media
        WHERE loan_id = %s AND kind = %s AND job_id IS NOT DISTINCT FROM %s
            AND (%s::text IS NULL OR '/api/v1/media/' || id::text = %s)
    """, (loan_id, kind, job_id, url, url)).fetchone()
    return row["content"] if row else None


def photo_markup(content, alt, photo_class):
    if content is None:
        return ""
    with Image.open(BytesIO(content)) as source:
        image = ImageOps.exif_transpose(source)
        image.thumbnail((1200, 900))
        photo = BytesIO()
        image.convert("RGB").save(photo, format="JPEG", quality=85)
    src = b64encode(photo.getvalue()).decode("ascii")
    return f'<img class="photo {photo_class}" alt="{alt}" src="data:image/jpeg;base64,{src}">'


def report_date(value, timezone, *, seconds=False):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    pattern = "%d %b %Y, %H:%M:%S %Z" if seconds else "%d %b %Y, %H:%M %Z"
    return value.astimezone(timezone).strftime(pattern)


def report_elapsed(seconds):
    sign = "−" if seconds < 0 else ""
    hours, remainder = divmod(abs(seconds), 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{sign}{hours} h {minutes} m {seconds} s"


def capture_status(entry, default):
    if entry and entry["job"]:
        job = entry["job"]
        if job["reset_pending"]:
            return "Cancelled · waiting for station reset"
        return STATUS_LABELS.get(job["status"], default)
    return default


def latest_station_pdf(conn, record_id, loan):
    if report := loan["station_report"]:
        content = media_content(conn, record_id, "station_pdf", job_id=report["job_id"], url=report["station_pdf_url"])
        if content is not None:
            return content
    if loan["result"]:
        raise HTTPException(422, "The station PDF for this loan is missing.")
    return None


def recording_annotations(reader):
    for page_number, page in enumerate(reader.pages):
        for (job_id, field), rectangle in page_video_links(page):
            try:
                coordinates = tuple(float(value) for value in rectangle.get_object())
            except (TypeError, ValueError, AttributeError):
                continue
            if len(coordinates) == 4 and all(isfinite(value) for value in coordinates):
                yield page_number, field, video_url(job_id, field), coordinates


def render_loan_report(conn, record_id, loan, *, base_url):
    loan_id = loan["loan_id"]
    timezone = ZoneInfo(loan["timezone"])
    customer_photo = photo_markup(media_content(conn, record_id, "customer_photo"), "Customer photo", "customer-photo")
    content = [f"""
        <header><p>EMBSYS LOS</p><h1>Loan report · {loan_id}</h1></header>
        <section class="customer">
            <h2>Customer and loan</h2>{customer_photo}
            <p><strong>Customer</strong> {escape(loan["customer_name"])}</p>
            <p><strong>Branch</strong> {escape(loan["branch_name"])} ({escape(loan["branch_code"])})</p>
            <p><strong>Status</strong> {loan["status"].title()}</p>
            <p><strong>Created</strong> {report_date(loan["created_at"], timezone)}</p>
            <p><strong>Declared jewellery count</strong> {loan["declared_piece_count"]}</p>
        </section>
    """]
    jewellery = loan["result"]
    if jewellery:
        job_id = loan["job"]["job_id"]
        groups = sorted(jewellery["group_photos"], key=lambda group: datetime.fromisoformat(group["captured_at"]), reverse=True)
        latest = groups[0]
        group_image = photo_markup(
            media_content(conn, record_id, "group_photo", job_id=job_id, url=latest["photo_url"]),
            "Jewellery group photo", "group-photo",
        )
        weight = next((group["combined_weight_g"] for group in groups if group["combined_weight_g"] is not None), None)
        combined = f'<p><strong>Latest measured group weight</strong> {weight:.3f} g</p>' if weight is not None else ""
        synthetic = "<p>Synthetic evidence from the station simulator.</p>" if jewellery["synthetic"] else ""
        content.append(f"""
            <section><h2>Jewellery capture</h2>
                <p>{len(jewellery["items"])} captured · Station {escape(loan["job"]["station_id"])}</p>
                {synthetic}{combined}
                <p><strong>Latest group photo</strong> {report_date(latest["captured_at"], timezone)}</p>
                {group_image}
            </section>
        """)
    else:
        content.append(f'<section><h2>Jewellery capture</h2><p>{capture_status(loan, "Pending capture")}</p></section>')

    timing = loan["tare_timing"]
    if timing["pledge_captured_at"]:
        pledge_time = report_date(timing["pledge_captured_at"], timezone, seconds=True)
        release_time = "Pending"
        elapsed = "Pending release"
        if timing["release_captured_at"]:
            release_time = report_date(timing["release_captured_at"], timezone, seconds=True)
            elapsed = report_elapsed(timing["elapsed_seconds"])
        content.append(f"""
            <section><h2>Loan timing</h2>
                <p><strong>Pledge captured</strong> {pledge_time}</p>
                <p><strong>Release captured</strong> {release_time}</p>
                <p><strong>Elapsed from pledge to release</strong> {elapsed}</p>
            </section>
        """)

    for operation in ("pledge", "release"):
        entry = loan[operation]
        result = entry["result"] if entry else None
        if result:
            tare_photo = photo_markup(
                media_content(conn, record_id, f"{operation}_photo", job_id=entry["job"]["job_id"], url=result["photo_url"]),
                f"Verified {operation} tare photo", "tare-photo",
            )
            content.append(f"""
                <section><h2>{operation.title()} tare</h2>
                    <p><strong>Packet</strong> {escape(result["packet_id"])} · <strong>Weight</strong> {result["weight_g"]:.3f} g</p>
                    <p><strong>Verification</strong> {escape(result["verification_result"])} ·
                        <strong>Captured</strong> {report_date(result["captured_at"], timezone, seconds=True)}</p>
                    {tare_photo}
                </section>
            """)
        else:
            content.append(f'<section><h2>{operation.title()} tare</h2><p>{capture_status(entry, "Pending")}</p></section>')
    if closure := loan["closure"]:
        content.append(f"""
            <section><h2>Loan closure</h2>
                <p>{escape(closure["closed_by_name"])} · {report_date(closure["closed_at"], timezone)}</p>
            </section>
        """)
    origin = base_url.rstrip("/")
    current_video = loan["loan_video"]
    current_url = origin + current_video["url"] if current_video else None
    station_pdf = latest_station_pdf(conn, record_id, loan)
    reader = None
    annotations = []
    if station_pdf:
        content.append("<p>Weight Scale Automation report follows.</p>")
        try:
            reader = PdfReader(BytesIO(station_pdf))
            if reader.is_encrypted or not reader.pages:
                raise ValueError("Encrypted or empty station PDF")
            annotations = list(recording_annotations(reader))
        except PDF_ERRORS as exc:
            raise HTTPException(422, "The uploaded station PDF could not be merged.") from exc
    if current_url:
        # Reuse the station's printed link, even when it points to an earlier merge.
        existing = next(((page, rect) for page, field, _, rect in annotations if field == "loan_video"), None)
        annotations = []
        if existing:
            page, rect = existing
            annotations.append((page, "loan_video", current_url, rect))
        else:
            content.append(f'<p><a href="{escape(current_url, quote=True)}">Watch loan capture video</a></p>')
    elif annotations:
        legacy_refs = {video_url(ref["job_id"], ref["video"]) for ref in loan["station_report"]["report_video_refs"]}
        annotations = [(page, field, origin + path, rect) for page, field, path, rect in annotations
                       if field != "loan_video" and path in legacy_refs]
    html = f'''<!doctype html><html lang="en"><meta charset="utf-8">
        <title>EMBSYS LOS Loan {loan_id}</title><meta name="author" content="EMBSYS LOS">
        <style>{REPORT_STYLES}</style>{"".join(content)}'''
    summary = HTML(string=html).write_pdf()
    if reader is None:
        return summary

    with PdfWriter() as combined:
        combined.append(BytesIO(summary), import_outline=False)
        try:
            first_station_page = len(combined.pages)
            for page in reader.pages:
                combined.add_page(page, excluded_keys=("/AA", "/Annots"))
            for page, _, url, rect in annotations:
                combined.add_annotation(first_station_page + page, Link(rect=rect, url=url))
        except PDF_ERRORS as exc:
            raise HTTPException(422, "The uploaded station PDF could not be merged.") from exc
        combined.add_metadata({"/Title": f"EMBSYS LOS Loan {loan_id}", "/Author": "EMBSYS LOS"})
        output = BytesIO()
        combined.write(output)
    return output.getvalue()
