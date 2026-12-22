from base64 import b64encode
from html import escape
from io import BytesIO
from math import isfinite
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from PIL import Image, ImageOps
from pypdf import PdfReader, PdfWriter
from pypdf.annotations import Link
from weasyprint import HTML

from .report_revisions import PDF_ERRORS, page_video_links
from .station_videos import video_url


REPORT_LOGO = Path(__file__).with_name("embsys_logo.svg").as_uri()

REPORT_STYLES = """
    @page { size: A4; margin: 18mm 17mm; }
    body { color: #172947; font: 11pt "Noto Sans", sans-serif; margin: 0; overflow-wrap: anywhere; }
    header { border-bottom: 2pt solid #246fe5; padding-bottom: 14pt; }
    .logo { display: block; width: 43mm; height: auto; }
    h1 { margin: 11pt 0 4pt; font-size: 24pt; }
    h2 { margin: 0 0 10pt; font-size: 14pt; }
    .loan-id { margin: 0; color: #385475; font-size: 12pt; }
    section { margin-top: 18pt; display: flow-root; }
    .customer-photo { float: right; max-height: 30mm; max-width: 32mm; margin: 0 0 6pt 12pt; }
    dl { margin: 0; }
    dt { float: left; width: 110pt; color: #455b77; }
    dd { margin: 0 0 8pt 120pt; font-weight: 600; }
    .video { display: inline-block; color: #174eaa; background: #edf4ff;
             padding: 8pt 12pt; border: 1px solid #cadcf8; border-radius: 4pt; font-weight: 600; }
"""


def media_content(conn, loan_id, kind, *, job_id=None, url=None):
    row = conn.execute("""
        SELECT content FROM private_media
        WHERE loan_id = %s AND kind = %s AND job_id IS NOT DISTINCT FROM %s
            AND (%s::text IS NULL OR '/api/v1/media/' || id::text = %s)
    """, (loan_id, kind, job_id, url, url)).fetchone()
    return row["content"] if row else None


def customer_photo_markup(content):
    if content is None:
        return ""
    with Image.open(BytesIO(content)) as source:
        image = ImageOps.exif_transpose(source)
        image.thumbnail((1200, 900))
        photo = BytesIO()
        image.convert("RGB").save(photo, format="JPEG", quality=85)
    src = b64encode(photo.getvalue()).decode("ascii")
    return f'<img class="customer-photo" alt="Customer photo" src="data:image/jpeg;base64,{src}">'


def report_date(value, timezone):
    return value.astimezone(timezone).strftime("%d %b %Y, %H:%M %Z")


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
    customer_photo = customer_photo_markup(media_content(conn, record_id, "customer_photo"))
    origin = base_url.rstrip("/")
    current_video = loan["loan_video"]
    current_url = origin + current_video["url"] if current_video else None
    station_pdf = latest_station_pdf(conn, record_id, loan)
    reader = None
    annotations = []
    if station_pdf:
        try:
            reader = PdfReader(BytesIO(station_pdf))
            if reader.is_encrypted or not reader.pages:
                raise ValueError("Encrypted or empty station PDF")
            if current_url:
                annotations = [(page, current_url, rect) for page, field, _, rect in recording_annotations(reader)
                               if field == "loan_video"]
            else:
                legacy_refs = {video_url(ref["job_id"], ref["video"]) for ref in loan["station_report"]["report_video_refs"]}
                annotations = [(page, origin + path, rect) for page, field, path, rect in recording_annotations(reader)
                               if field != "loan_video" and path in legacy_refs]
        except PDF_ERRORS as exc:
            raise HTTPException(422, "The uploaded station PDF could not be merged.") from exc

    video_link = ""
    if current_url:
        url = escape(current_url, quote=True)
        video_link = f'<p><a class="video" href="{url}">Watch loan capture video</a></p>'
    station_status = "" if station_pdf else "<p>Station report pending.</p>"
    html = f"""<!doctype html><html lang="en"><meta charset="utf-8">
        <title>EMBSYS LOS Loan {loan_id}</title><meta name="author" content="EMBSYS LOS">
        <style>{REPORT_STYLES}</style>
        <header>
            <img class="logo" src="{REPORT_LOGO}" alt="EMBSYS">
            <h1>Loan report</h1>
            <p class="loan-id">{loan_id}</p>
        </header>
        <section>
            <h2>Customer summary</h2>
            {customer_photo}
            <dl>
                <dt>Customer</dt><dd>{escape(loan["customer_name"])}</dd>
                <dt>Branch</dt><dd>{escape(loan["branch_name"])} ({escape(loan["branch_code"])})</dd>
                <dt>Status</dt><dd>{loan["status"].title()}</dd>
                <dt>Created</dt><dd>{report_date(loan["created_at"], timezone)}</dd>
                <dt>Declared pieces</dt><dd>{loan["declared_piece_count"]}</dd>
            </dl>
            {video_link}{station_status}
        </section>"""
    summary = HTML(string=html).write_pdf()
    if reader is None:
        return summary

    with PdfWriter() as combined:
        combined.append(BytesIO(summary), import_outline=False)
        try:
            first_station_page = len(combined.pages)
            for page in reader.pages:
                combined.add_page(page, excluded_keys=("/AA", "/Annots"))
            for page, url, rect in annotations:
                combined.add_annotation(first_station_page + page, Link(rect=rect, url=url))
        except PDF_ERRORS as exc:
            raise HTTPException(422, "The uploaded station PDF could not be merged.") from exc
        combined.add_metadata({"/Title": f"EMBSYS LOS Loan {loan_id}", "/Author": "EMBSYS LOS"})
        output = BytesIO()
        combined.write(output)
    return output.getvalue()
