#!/usr/bin/env python3
"""Drive the same check-in, acknowledgement and result API as a physical station."""
import argparse
import io
import json
import os
import time
from math import cos, pi, sin
from pathlib import Path

import httpx
from PIL import Image, ImageDraw, ImageFont
from reportlab.pdfgen import canvas

ROOT = Path(__file__).resolve().parent.parent
TYPES = ("Ring", "Bangle", "Pendant", "Earring", "Chain")


def read_env():
    settings = {}
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            key, found, value = line.strip().partition("=")
            if found and key and not key.startswith("#"):
                settings[key] = value.strip().strip("'\042")
    return settings | dict(os.environ)


def jewellery_image(loan_id, numbers, *, group=False):
    image = Image.new("RGB", (720, 480), "#26332b")
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, 719, 65), fill="#17251f")
    title_font = ImageFont.load_default(size=23)
    detail_font = ImageFont.load_default(size=18)
    draw.text((28, 18), "SYNTHETIC STATION EVIDENCE", font=title_font, fill="#f5de9c")
    draw.rounded_rectangle((25, 84, 695, 409), radius=18, fill="#374039", outline="#627063", width=2)
    step = 615 / max(1, len(numbers))
    for index, number in enumerate(numbers):
        x, y = round(52 + step * (index + 0.5)), 240
        radius = min(90, step * 0.36)
        for offset, fill in ((0, "#8e6335"), (7, "#d6a554"), (13, "#f2ce78")):
            r = radius - offset
            draw.ellipse((x - r, y - r, x + r, y + r), outline=fill, width=6)
        for joint in range(8):
            angle = joint * pi / 4
            bead_x, bead_y = x + cos(angle) * (radius - 4), y + sin(angle) * (radius - 4)
            draw.ellipse((bead_x - 4, bead_y - 4, bead_x + 4, bead_y + 4), fill="#ebbf6b")
        draw.text((x, y + radius + 21), f"Item {number}", anchor="mt", font=detail_font, fill="#e9eee8")
    label = "Group image" if group else TYPES[(numbers[0] - 1) % len(TYPES)]
    draw.text((28, 432), f"Loan {loan_id}  /  {label}", font=detail_font, fill="#e9eee8")
    data = io.BytesIO()
    image.save(data, format="PNG")
    return data.getvalue()


def report(job, items):
    data = io.BytesIO()
    pdf = canvas.Canvas(data, invariant=True)
    loan_id = job.get("los_loan_id", job["loan_id"])
    pdf.setTitle(f"Synthetic station report for loan {loan_id}")
    pdf.setFont("Helvetica-Bold", 17)
    pdf.drawString(45, 800, "SYNTHETIC STATION REPORT")
    pdf.setFont("Helvetica", 12)
    pdf.drawString(45, 774, f"Loan {loan_id} / {job['station_id']}")
    pdf.drawString(45, 753, f"Captured {job['acknowledged_at']}")
    y = 710
    for item in items:
        if y < 60:
            pdf.showPage()
            pdf.setFont("Helvetica", 12)
            y = 780
        pdf.drawString(45, y, f"{item['item_number']}. {item['jewellery_type']} ({item['weight_g']:.3f} g)")
        y -= 16
    pdf.save()
    return data.getvalue()


def payload(job):
    items = [
        {
            "item_number": number,
            "jewellery_type": TYPES[(number - 1) % len(TYPES)],
            "weight_g": round(1.25 + (number % 29) * 1.375, 3),
            "captured_at": job["acknowledged_at"],
            "photo": f"item_{number}",
        }
        for number in range(1, job["declared_piece_count"] + 1)
    ]
    manifest = {
        "synthetic": True,
        "items": items,
        "group_photos": [{
            "captured_at": job["acknowledged_at"],
            "combined_weight_g": round(sum(item["weight_g"] for item in items), 3),
            "photo": "group",
        }],
        "station_pdf": "report",
    }
    loan_id = job.get("los_loan_id", job["loan_id"])
    files = {
        item["photo"]: (f"{item['photo']}.png", jewellery_image(loan_id, [item["item_number"]]), "image/png")
        for item in items
    }
    files["group"] = (
        "group.png", jewellery_image(loan_id, list(range(1, min(len(items), 8) + 1)), group=True), "image/png",
    )
    files["report"] = ("report.pdf", report(job, items), "application/pdf")
    return manifest, files


def station_client(url, station_id, token):
    return httpx.Client(
        base_url=url.rstrip("/") + "/api/v1/station/", timeout=90,
        headers={"X-Station-ID": station_id, "Authorization": f"Bearer {token}"},
    )


def poll(client):
    response = client.post("check-in")
    response.raise_for_status()
    job = response.json()["job"]
    if job is None or job["operation"] != "capture_jewellery":
        return None
    path = f"jobs/{job['job_id']}"
    response = client.post(f"{path}/acknowledge")
    response.raise_for_status()
    job = response.json()["job"]
    if job["status"] == "completed":
        return job
    manifest, files = payload(job)
    response = client.post(f"{path}/result", data={"manifest": json.dumps(manifest)}, files=files)
    response.raise_for_status()
    return response.json()["job"]


def main():
    settings = read_env()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=settings.get("LOS_URL", "http://127.0.0.1:" + settings.get("LOS_PORT", "8080")))
    parser.add_argument("--once", action="store_true", help="Check in once and complete any assigned job.")
    parser.add_argument("--interval", type=float, default=3, help="Seconds between polls.")
    options = parser.parse_args()
    if options.interval <= 0:
        parser.error("--interval must be positive")
    if not all(settings.get(key) for key in ("LOS_STATION_ID", "LOS_STATION_TOKEN")):
        parser.error("Set LOS_STATION_ID and LOS_STATION_TOKEN in the environment or the private .env.")
    with station_client(options.url, settings["LOS_STATION_ID"], settings["LOS_STATION_TOKEN"]) as client:
        while True:
            try:
                job = poll(client)
                if job:
                    loan_id = job.get("los_loan_id", job["loan_id"])
                    print(f"Uploaded synthetic evidence for loan {loan_id}.", flush=True)
                elif options.once:
                    print("Station checked in. No jewellery job to process.")
            except httpx.HTTPStatusError as exc:
                print(f"Station API rejected {exc.request.url.path} with HTTP {exc.response.status_code}.", flush=True)
                if options.once or exc.response.status_code in (401, 403):
                    return 1
            except httpx.RequestError as exc:
                print(f"Station connection failed ({type(exc).__name__}); assignment can be resumed.", flush=True)
                if options.once:
                    return 1
            if options.once:
                return 0
            time.sleep(options.interval)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        pass
