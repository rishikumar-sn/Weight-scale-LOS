import hashlib
import io
from uuid import uuid4

from fastapi import HTTPException
from PIL import Image, ImageOps, UnidentifiedImageError
from pillow_heif import register_heif_opener
from starlette.datastructures import UploadFile

MIB = 1024 * 1024
MAX_IMAGE_BYTES = 12 * MIB
MAX_PDF_BYTES = 32 * MIB
MAX_RESULT_BYTES = 256 * MIB
EVIDENCE_IMAGE_FORMATS = ("JPEG", "PNG")
CUSTOMER_IMAGE_FORMATS = EVIDENCE_IMAGE_FORMATS + ("WEBP", "AVIF", "HEIF", "BMP", "GIF", "TIFF")

register_heif_opener(thumbnails=False)


def read_media(upload, kind):
    if not isinstance(upload, UploadFile):
        raise HTTPException(422, f"Missing file for {kind}.")
    is_pdf = kind == "station_pdf"
    maximum = MAX_PDF_BYTES if is_pdf else MAX_IMAGE_BYTES
    if upload.size is not None and upload.size > maximum:
        raise HTTPException(413, f"{kind} exceeds the file size limit.")
    upload.file.seek(0)
    data = upload.file.read(maximum + 1)
    if len(data) > maximum:
        raise HTTPException(413, f"{kind} exceeds the file size limit.")
    if is_pdf:
        if not data.startswith(b"%PDF-") or not data.rstrip().endswith(b"%%EOF"):
            raise HTTPException(422, "The station report must be a PDF.")
        return "application/pdf", data
    is_customer_photo = kind == "customer_photo"
    formats = CUSTOMER_IMAGE_FORMATS if is_customer_photo else EVIDENCE_IMAGE_FORMATS
    try:
        with Image.open(io.BytesIO(data), formats=formats) as image:
            if image.width * image.height > 24_000_000:
                raise HTTPException(422, "Images must contain at most 24 million pixels.")
            if getattr(image, "is_animated", False):
                raise HTTPException(422, "Use a still image.")
            image.load()
            if is_customer_photo:
                return "image/jpeg", customer_jpeg(image)
            mime = Image.MIME[image.format]
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError, RuntimeError, Image.DecompressionBombError) as exc:
        message = ("Choose a readable JPG, PNG, WebP, AVIF, HEIC, BMP, GIF or TIFF photo."
                   if is_customer_photo else "Photos must be readable JPEG or PNG images.")
        raise HTTPException(422, message) from exc
    return mime, data


def customer_jpeg(source):
    image = ImageOps.exif_transpose(source)
    image.thumbnail((2048, 2048))
    if "A" in image.getbands() or "transparency" in image.info:
        rgba = image.convert("RGBA")
        image = Image.new("RGB", rgba.size, "white")
        image.paste(rgba, mask=rgba.getchannel("A"))
    else:
        image = image.convert("RGB")
    output = io.BytesIO()
    image.save(output, format="JPEG", quality=91)
    return output.getvalue()


def media_hash(upload, kind):
    if not isinstance(upload, UploadFile):
        raise HTTPException(422, f"Missing file for {kind}.")
    limit = MAX_PDF_BYTES if kind == "station_pdf" else MAX_IMAGE_BYTES
    if not upload.size or upload.size > limit:
        raise HTTPException(413 if upload.size else 422, f"Invalid file size for {kind}.")
    upload.file.seek(0)
    checksum = hashlib.sha256()
    for chunk in iter(lambda: upload.file.read(MIB), b""):
        checksum.update(chunk)
    return checksum.hexdigest()


def save_media(conn, loan_id, job_id, kind, upload):
    mime, data = read_media(upload, kind)
    media_id = uuid4()
    conn.execute("""
        INSERT INTO private_media (id, loan_id, job_id, kind, mime_type, content)
        VALUES (%s, %s, %s, %s, %s, %s)
    """, (media_id, loan_id, job_id, kind, mime, data))
    return f"/api/v1/media/{media_id}"
