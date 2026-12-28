"""Remote audit worker for the separate Weight Scale application's call controller.

This module is copied into the machine application. The call controller supplies
the existing authenticated transport and local lease check, and owns its threads.
"""
from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from http.client import HTTPConnection, HTTPSConnection
from threading import Lock
from time import monotonic, sleep
from uuid import uuid4
from urllib.parse import urlencode, urlsplit

UTC = timezone.utc
ACCET = re.compile(r"^(ST|US),\s*(GS|NT),\s*([+-]?)\s*(\d+(?:\.\d+)?)\s*g$", re.I)
GRAMS = re.compile(r"(?:WEIGHT\s*=\s*)?([+-]?\d+(?:\.\d+)?)\s*(?:g|gm)?$", re.I)
COMMANDS = {"CAPTURE_EVIDENCE", "SCAN_PACKET", "CAPTURE_WEIGHT", "CAPTURE_JEWELLERY_IMAGE", "CHECK_SCALE_STATUS"}


def utc():
    return datetime.now(UTC)


def normalize_reading(snapshot):
    raw = snapshot.get("raw", "").strip()
    hardware = ACCET.fullmatch(raw)
    grams = GRAMS.fullmatch(raw)
    if not snapshot.get("capture_allowed") or not snapshot.get("reading_at") or not (hardware or grams):
        return {"connected": False}
    if hardware:
        stable, mode, sign, value = hardware.groups()
        weight = Decimal(sign + value)
        status = {"stable": stable.upper() == "ST", "mode": "NET" if mode.upper() == "NT" else "GROSS"}
    else:
        weight = Decimal(grams.group(1))
        status = {"stable": None, "mode": None}
    precision = max(0, -weight.as_tuple().exponent)
    if precision > 6:
        return {"connected": False}
    return {"connected": True, "weight_g": str(weight), "precision": precision,
            "reading_at": snapshot["reading_at"], **status}


def normalize_scan(scan):
    code = (scan.get("status") or "").upper()
    barcode, qr = scan.get("barcode"), scan.get("qr_code")
    if (scan.get("barcode_format") or "").upper().replace("_", "") in {"QR", "QRCODE"}:
        qr, barcode = qr or barcode, None
    ocr = scan.get("printed_packet_number")
    detections = len(scan.get("detections", []))
    return {
        "barcode": barcode, "qr_code": qr, "printed_packet_number": ocr,
        "image_quality": "BLURRED" if "BLUR" in code or "BLUR" in (scan.get("message") or "").upper() else "CLEAR",
        "packet_count": max(detections, int(bool(barcode or qr or ocr))),
    }


class AuditAgent:
    """The caller runs telemetry separately from image capture and scan polling."""

    def __init__(self, request, owns_active_lease, camera, scale, scanner, journal_path, operator_name=None):
        self.request = request
        self.owns_active_lease = owns_active_lease
        self.camera = camera
        self.scale = scale
        self.scanner = scanner
        self.journal_path = journal_path
        self.operator_name = operator_name
        self.telemetry_lock = Lock()
        self.command_lock = Lock()
        self.last_sample = None
        self.last_generation = None
        self.readings = {}
        with closing(sqlite3.connect(journal_path)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS commands (
                    id TEXT PRIMARY KEY, generation TEXT NOT NULL, expires_at TEXT NOT NULL,
                    metadata TEXT, image BLOB, failure TEXT, settled INTEGER NOT NULL DEFAULT 0
                )
            """)

    def require_lease(self, call_id, generation):
        if not self.owns_active_lease(call_id, generation):
            raise RuntimeError("The local active call lease is unavailable.")

    def telemetry(self, call_id, generation):
        self.require_lease(call_id, generation)
        sample = self.scale.snapshot()
        reading = normalize_reading(sample)
        key = (generation, sample.get("reading_id") if reading["connected"] else None)
        with self.telemetry_lock:
            if generation != self.last_generation:
                self.readings.clear()
                self.last_generation = generation
            if key == self.last_sample:
                return
            reading_id = str(uuid4())
            reading.setdefault("reading_at", utc().isoformat())
            self.request("POST", f"/calls/{call_id}/telemetry", json_body={
                **reading, "reading_id": reading_id, "reservation_generation": generation,
            })
            self.last_sample = key
            if reading["connected"]:
                self.readings[reading_id] = reading
                while len(self.readings) > 40:
                    del self.readings[next(iter(self.readings))]

    def messages(self, call_id, generation):
        self.require_lease(call_id, generation)
        return self.request("GET", f"/calls/{call_id}/messages")

    def message_state(self, call_id, generation, message_id, status):
        self.require_lease(call_id, generation)
        return self.request("POST", f"/calls/{call_id}/messages/{message_id}/ack",
                            json_body={"status": status, "reservation_generation": generation})

    def poll(self, call_id, generation):
        self.require_lease(call_id, generation)
        if not self.command_lock.acquire(blocking=False):
            return
        try:
            query = urlencode({"reservation_generation": generation})
            pending = self.request("GET", f"/calls/{call_id}/pending-actions?{query}")
            with closing(sqlite3.connect(self.journal_path)) as db, db:
                db.execute("DELETE FROM commands WHERE expires_at < ?", (utc().isoformat(),))
            for action in pending:
                if (action["schema_version"] == 1 and action["call_id"] == call_id
                        and action["reservation_generation"] == generation and action["action_type"] in COMMANDS):
                    self.execute(action)
        finally:
            self.command_lock.release()

    def execute(self, action):
        action_id, call_id = action["action_id"], action["call_id"]
        generation = action["reservation_generation"]
        path = f"/calls/{call_id}/audit-actions/{action_id}"
        expires = datetime.fromisoformat(action["expires_at"])
        if expires <= utc():
            return
        self.require_lease(call_id, generation)

        def change(status, **fields):
            self.require_lease(call_id, generation)
            self.request("POST", path + "/status", json_body={
                "status": status, "reservation_generation": generation, **fields,
            })

        with closing(sqlite3.connect(self.journal_path)) as db:
            row = db.execute("SELECT metadata, image, failure, settled FROM commands WHERE id = ?", (action_id,)).fetchone()
            if row and row[3]:
                return
            if action["status"] == "REQUESTED":
                change("RECEIVED")
            if action["status"] != "PROCESSING":
                change("PROCESSING")

            if row is None and action["status"] != "PROCESSING":
                # Commit before touching a device. A process that dies after this point will not capture twice.
                with db:
                    db.execute("INSERT INTO commands (id,generation,expires_at) VALUES (?,?,?)",
                               (action_id, generation, expires.astimezone(UTC).isoformat()))
                try:
                    metadata, image = self.capture(action)
                    failure = None
                except (RuntimeError, ValueError, OSError) as exc:
                    metadata, image, failure = None, None, str(exc)[:1000] or "Machine acquisition failed."
                except Exception:
                    metadata, image, failure = None, None, "Machine acquisition failed."
                with db:
                    db.execute("UPDATE commands SET metadata = ?, image = ?, failure = ? WHERE id = ?",
                               (json.dumps(metadata) if metadata else None, image, failure, action_id))
            elif row and (row[0] or row[2]):
                metadata = json.loads(row[0]) if row[0] else None
                image, failure = row[1], row[2]
            else:
                metadata, image, failure = None, None, "Machine restarted before the result was saved."
                with db:
                    db.execute("""
                        INSERT INTO commands (id,generation,expires_at,failure) VALUES (?,?,?,?)
                        ON CONFLICT (id) DO UPDATE SET failure = excluded.failure
                    """, (action_id, generation, expires.astimezone(UTC).isoformat(), failure))
            self.require_lease(call_id, generation)
            if failure:
                change("FAILED", error=failure)
            else:
                try:
                    self.request("POST", path + "/result", metadata=metadata, image=image)
                except StationError as exc:
                    if exc.status not in {413, 422}:
                        raise
                    failure = str(exc)[:1000] or "LOS rejected the machine evidence."
                    with db:
                        db.execute("UPDATE commands SET metadata = NULL, image = NULL, failure = ? WHERE id = ?",
                                   (failure, action_id))
                    change("FAILED", error=failure)
            with db:
                db.execute("UPDATE commands SET settled = 1, image = NULL WHERE id = ?", (action_id,))

    def capture(self, action):
        call_id, generation = action["call_id"], action["reservation_generation"]
        expires = datetime.fromisoformat(action["expires_at"])
        requested = datetime.fromisoformat(action["requested_at"])

        def check_active():
            self.require_lease(call_id, generation)
            if utc() >= expires:
                raise RuntimeError("The remote audit command expired.")

        check_active()
        metadata = {"reservation_generation": generation, "operator_name": self.operator_name}
        action_type = action["action_type"]
        if action_type == "CHECK_SCALE_STATUS":
            self.telemetry(call_id, generation)
            return metadata, None
        deadline = monotonic() + 1
        while True:
            check_active()
            frame, camera = self.camera.snapshot_frame()
            captured = datetime.fromisoformat(camera["captured_at"])
            if captured >= requested:
                break
            if monotonic() >= deadline:
                raise RuntimeError("A new camera frame is unavailable.")
            sleep(.04)
        metadata.update(captured_at=camera["captured_at"], width=frame.shape[1], height=frame.shape[0],
                        frame_sequence=camera.get("sequence"))
        if action_type == "CAPTURE_WEIGHT":
            reading_id = action["parameters"]["reading_id"]
            with self.telemetry_lock:
                reference = self.readings.get(reading_id)
            current = normalize_reading(self.scale.snapshot())
            if (not reference or not current["connected"] or current["stable"] is False
                    or current.get("mode") != reference.get("mode")
                    or Decimal(current["weight_g"]) != Decimal(reference["weight_g"])):
                raise RuntimeError("The scale changed before evidence was captured.")
            metadata["reading_id"] = reading_id
        if action_type == "SCAN_PACKET":
            metadata["recognition"] = normalize_scan(self.scanner.scan(frame, check_active=check_active))
        check_active()
        import cv2

        encoded, jpeg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 95])
        if not encoded:
            raise RuntimeError("Could not encode the original camera frame.")
        return metadata, jpeg.tobytes()


class StationError(Exception):
    def __init__(self, status, detail):
        super().__init__(str(detail))
        self.status = status


class StationTransport:
    """Transport for the enrolled StationConnection fields used by the existing machine backend."""

    def __init__(self, enrolled):
        self.enrolled = enrolled

    def __call__(self, method, path, *, json_body=None, metadata=None, image=None):
        station = self.enrolled
        endpoint = urlsplit(station.url)
        if (endpoint.scheme not in ("http", "https") or not endpoint.hostname or endpoint.username
                or endpoint.query or endpoint.fragment or endpoint.path.rstrip("/") not in ("", "/api/v1")
                or not path.startswith("/calls/")):
            raise ValueError("Invalid paired LOS URL or calling endpoint.")
        token = station.token_path.read_text(encoding="utf-8").strip() if station.token_path else station.token
        headers = {"Authorization": f"Bearer {token}", "X-Station-ID": station.station_id}
        body = None
        if metadata is not None:
            boundary = "embsys-" + uuid4().hex
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
            parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="metadata"\r\n\r\n'.encode(),
                     json.dumps(metadata).encode(), b"\r\n"]
            if image:
                header = (f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="capture.jpg"\r\n'
                          'Content-Type: image/jpeg\r\n\r\n')
                parts.extend([header.encode(), image, b"\r\n"])
            parts.append(f"--{boundary}--\r\n".encode())
            body = b"".join(parts)
        elif json_body is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(json_body).encode()
        factory = HTTPSConnection if endpoint.scheme == "https" else HTTPConnection
        with closing(factory(endpoint.hostname, endpoint.port, timeout=12 if metadata is not None else 3)) as connection:
            connection.request(method, "/api/v1" + path, body=body, headers=headers)
            with connection.getresponse() as response:
                if response.status == 204:
                    return None
                data = response.read()
                if response.status >= 300:
                    try:
                        detail = json.loads(data).get("detail", "LOS rejected the request.")
                    except (ValueError, AttributeError):
                        detail = "LOS rejected the request."
                    raise StationError(response.status, detail)
                return json.loads(data)
