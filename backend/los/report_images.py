import io
import logging
import re
from functools import lru_cache
from threading import Lock

from pypdf import PdfReader, mult
from pypdf.errors import PdfReadError

from .db import connect

LOG = logging.getLogger(__name__)
MIB = 1024 * 1024
MAX_PREVIEW_PDF_BYTES = 12 * MIB
MAX_PREVIEW_BYTES = 12 * MIB
JEWEL_LABEL = re.compile(r"J([1-9][0-9]{0,2})")
PREVIEW_LOCK = Lock()


def inventory_images(page):
    """Find report images at the intersection of a numbered row and the Image column."""
    text_positions = {}
    row_positions = []
    image_positions = []

    def visit_text(text, cm, tm, font, size):
        label = text.strip()
        x, y = mult(tm, cm)[4:6]
        if label in ("S/N", "Image"):
            text_positions[label] = (x, y)
        match = JEWEL_LABEL.fullmatch(label)
        if match:
            row_positions.append((int(match[1]), x, y))

    def visit_operand(operator, operands, cm, _tm):
        if operator == b"Do":
            width, _, _, height, x, y = cm
            if width > 0 and height > 0:
                image_positions.append((operands[0], x, y, y + height))

    page.extract_text(visitor_text=visit_text, visitor_operand_before=visit_operand)
    if text_positions.keys() != {"S/N", "Image"}:
        return
    serial_x, header_y = text_positions["S/N"]
    image_x, image_header_y = text_positions["Image"]
    if abs(header_y - image_header_y) > 2 or image_x <= serial_x:
        return

    for number, x, y in row_positions:
        if abs(x - serial_x) > 2 or y >= header_y:
            continue
        candidates = [
            name for name, left, bottom, top in image_positions
            if abs(left - image_x) <= 2 and bottom <= y <= top < header_y
        ]
        if len(candidates) == 1:
            yield number, candidates[0]


def report_previews(pdf):
    """Reuse the small, already-cropped images printed in the station report."""
    previews = {}
    size = 0
    try:
        reader = PdfReader(io.BytesIO(pdf))
        if reader.is_encrypted:
            return previews
        for page in reader.pages:
            contents = page.get_contents()
            if contents is None or len(contents.get_data()) > MIB:
                continue
            for number, name in inventory_images(page):
                objects = page["/Resources"]["/XObject"]
                obj = objects[name].get_object()
                if obj.get("/Subtype") != "/Image" or int(obj["/Width"]) * int(obj["/Height"]) > 1_000_000:
                    continue
                image = page.images[name]
                if not image.name.lower().endswith((".jpg", ".jpeg", ".png")):
                    continue
                size += len(image.data)
                if size > MAX_PREVIEW_BYTES:
                    return previews
                mime = "image/png" if image.name.lower().endswith(".png") else "image/jpeg"
                previews[number] = (mime, image.data)
    except (PdfReadError, OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        LOG.info("Could not extract some station report previews. Original photos remain available.")
    return previews


@lru_cache(maxsize=3)
def load_report_previews(report_id):
    with connect() as conn:
        row = conn.execute("""
            SELECT content FROM private_media
            WHERE id = %s AND kind = 'station_pdf' AND octet_length(content) <= %s
        """, (report_id, MAX_PREVIEW_PDF_BYTES)).fetchone()
    return report_previews(row["content"]) if row else {}


def report_preview(report_id, item_number):
    # Coalesce the requests for several thumbnails in the same report.
    with PREVIEW_LOCK:
        return load_report_previews(report_id).get(item_number)
