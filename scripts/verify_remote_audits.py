#!/usr/bin/env python3
"""Remote audit HTTP, business event, reservation, and report integration tests."""
import io
import json
import os
import re
import sys
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from PIL import Image
from livekit import api
from pypdf import PdfReader

from verify_live_calls import CALLS, PREFIX, LiveCallsTest, call_media, connect, reconcile
from los.call_state import now
from los.audit_loans import Recognition, scan_result

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "station"))
from remote_audit_agent import AuditAgent, StationError

buffer = io.BytesIO()
Image.new("RGB", (160, 120), "#25483e").save(buffer, format="JPEG")
JPEG = buffer.getvalue()


class RemoteAuditTest(LiveCallsTest):
    def setUp(self):
        super().setUp()
        flags = patch.dict(os.environ, {"REMOTE_AUDIT_ENABLED": "1"})
        flags.start()
        self.addCleanup(flags.stop)
        self.staff = self.clients["a1"]
        self.machine = self.clients[self.station_a]
        self.manager = self.clients["super"]

    def activate(self, capability=True):
        if capability:
            self.check(self.machine.post(CALLS + "/capabilities", json={
                "media_mode": "backend_camera", "local_idle": True, "remote_audit_version": 1,
            }))
        call = self.create(self.station_a, target="branch_admin")
        self.confirm(self.station_a, call, "local-ready")
        self.active = self.action("a1", call, "accept")
        self.call_id = call["call_id"]
        self.base = f"{CALLS}/{self.call_id}"
        self.generation = self.view(self.station_a, call)["reservation_generation"]
        reconcile(self.call_id)
        sources = {"los_ui": api.TrackSource.MICROPHONE, "station_ui": api.TrackSource.MICROPHONE,
                   "station_camera": api.TrackSource.CAMERA}
        for role in sources:
            client = self.staff if role == "los_ui" else self.machine
            self.check(client.post(self.base + "/media-status", json={
                "participant_role": role, "connection_state": "connected", "audio_ready": True, "video_ready": True,
            }))
        with connect() as conn:
            record = conn.execute("SELECT * FROM video_call_sessions WHERE id = %s", (self.call_id,)).fetchone()
        self.participants = [api.ParticipantInfo(identity=identity, state=api.ParticipantInfo.ACTIVE,
                                                tracks=[api.TrackInfo(source=sources[role], muted=True)])
                             for role, (identity, _) in call_media.roles(record).items()]
        reconcile(self.call_id)
        self.active = self.view("a1", call)
        self.assertEqual(self.active["status"], "ACTIVE")

    def sample(self, weight="42.550", *, connected=True, stable=True, timestamp=None, expect=204):
        payload = {
            "reservation_generation": self.generation, "reading_id": str(uuid4()),
            "reading_at": (timestamp or now()).isoformat(), "connected": connected,
        }
        if connected:
            payload.update(weight_g=weight, precision=3, stable=stable, mode="GROSS")
        self.check(self.machine.post(self.base + "/telemetry", json=payload), expect)
        return payload

    def start_audit(self):
        self.audit = self.check(self.staff.post(self.base + "/audits"), 201)
        self.assertEqual(self.check(self.staff.post(self.base + "/audits"), 201)["id"], self.audit["id"])
        self.report = PREFIX + "/audits/" + self.audit["id"]
        return self.audit

    def execute(self, action_type, expect=201, **params):
        return self.check(self.staff.post(self.base + "/audit-actions", json={
            "action_type": action_type, "request_id": str(uuid4()), **params,
        }), expect)

    def pending(self, code=200):
        return self.check(self.machine.get(self.base + "/pending-actions",
                                          params={"reservation_generation": self.generation}), code)

    def processing(self, command):
        path = self.base + "/audit-actions/" + command["action_id"]
        self.check(self.machine.post(path + "/status", json={
            "reservation_generation": str(uuid4()), "status": "RECEIVED",
        }), 409)
        for status in ("RECEIVED", "PROCESSING"):
            payload = {"reservation_generation": self.generation, "status": status}
            self.assertEqual(self.check(self.machine.post(path + "/status", json=payload))["status"], status)
            self.assertEqual(self.check(self.machine.post(path + "/status", json=payload))["status"], status)
        return path

    def upload(self, command, path, expect=200, mime="image/jpeg", **fields):
        metadata = {"reservation_generation": self.generation, "captured_at": now().isoformat(),
                    "operator_name": "Test operator", **fields}
        result = self.machine.post(path + "/result", data={"metadata": json.dumps(metadata)},
                                   files={"image": ("capture.jpg", JPEG, mime)})
        self.check(result, expect)
        if expect == 200:
            self.assertEqual(result.json()["status"], "COMPLETED")
            same = self.machine.post(path + "/result", data={"metadata": json.dumps(metadata)},
                                     files={"image": ("capture.jpg", JPEG, mime)})
            self.check(same)
            return next(a for a in self.check(self.staff.get(self.base + "/audit-actions"))
                        if a["action_id"] == command["action_id"])

    def make_loan(self, packet, foreign=False, closed=False):
        user = "b1" if foreign else "a1"
        branch = self.b if foreign else self.a
        station = self.station_b if foreign else self.station_a
        loan = self.check(self.clients[user].post(PREFIX + "/loans", data={
            "branch_code": branch, "customer_name": "Fixture", "declared_piece_count": 1,
        }), 201)
        job, photo = uuid4(), uuid4()
        public_id = loan["loan_id"]
        with connect() as conn:
            row = conn.execute("SELECT id FROM loans WHERE loan_number = %s", (public_id,)).fetchone()
            loan_id = row["id"]
            conn.execute("UPDATE loans SET status = %s WHERE id = %s", ("closed" if closed else "active", loan_id))
            conn.execute("""
                INSERT INTO station_jobs (id,loan_id,station_id,operation,status,initiated_by,completed_at)
                VALUES (%s,%s,%s,'pledge','completed',%s,clock_timestamp())
            """, (job, loan_id, station, self.users[user]))
            conn.execute("INSERT INTO private_media (id,loan_id,job_id,kind,mime_type,content) VALUES (%s,%s,%s,%s,%s,%s)",
                         (photo, loan_id, job, "pledge_photo", "image/jpeg", JPEG))
            from psycopg.types.json import Jsonb
            conn.execute("INSERT INTO pledge_results (job_id,submission_digest,manifest) VALUES (%s,'fixture',%s)",
                         (job, Jsonb({
                             "confirmed": True, "verification_result": "MATCH", "packet_id": packet,
                             "weight_g": 42.56, "captured_at": now().isoformat(), "photo_url": f"/api/v1/media/{photo}",
                         })))
        return public_id

    def test_audit_older_machine_call_and_chat_permissions(self):
        self.activate(capability=False)
        self.check(self.staff.post(self.base + "/audits"), 409)
        self.check(self.clients["a2"].post(self.base + "/audits"), 403)
        self.assertEqual(self.action("a1", self.active, "end")["status"], "ENDING")

    def test_audit_weight_chat_and_private_evidence(self):
        loan = self.make_loan("WT-42")
        self.activate()
        self.start_audit()
        templates = self.check(self.staff.get(PREFIX + "/quick-chat-templates"))
        self.assertEqual(len(templates), 34)
        self.check(self.staff.post(PREFIX + "/quick-chat-templates", json={
            "category": "General", "translations": {"en": "test", "ta": "test", "hi": "test"},
        }), 403)
        payload = {"request_id": str(uuid4()), "language": "ta", "template_id": templates[0]["id"]}
        with self.staff.websocket_connect(CALLS + "/events") as socket:
            self.assertEqual(socket.receive_json()["type"], "connection.ready")
            self.sample()
            event = next(event for _ in range(10) if (event := socket.receive_json())["type"] == "call.weight.updated"
                         and event["payload"]["valid"])
            self.assertEqual(event["payload"]["reading"]["weight_g"], "42.550")
        msg = self.check(self.staff.post(self.base + "/messages", json=payload), 201)
        self.assertEqual(self.check(self.staff.post(self.base + "/messages", json=payload), 201)["id"], msg["id"])
        self.assertEqual(msg["content"], templates[0]["translations"]["ta"])
        custom = self.check(self.staff.post(self.base + "/messages", json={
            "request_id": str(uuid4()), "language": "en", "content": "Hold the item steady.",
        }), 201)
        inbox = self.check(self.machine.get(self.base + "/messages"))
        self.assertEqual([entry["id"] for entry in inbox], [msg["id"], custom["id"]])
        self.assertEqual([entry["content"] for entry in inbox], [msg["content"], "Hold the item steady."])
        for entry in inbox:
            self.assertEqual(entry["status"], "SENT")
            self.assertNotIn("delivered_at", entry)
            self.assertNotIn("acknowledged_at", entry)
        self.assertEqual(self.check(self.staff.get(self.base + "/messages")), inbox)
        link = self.check(self.staff.post(self.base + "/audit-loans", json={"loan_id": loan}), 201)
        policy = PREFIX + "/audit-weight-policies/EMPTY_PACKET/3"
        self.check(self.manager.put(policy, json={"tolerance_g": "0.010", "fallback_samples": 3, "fallback_spread_g": "0.001"}))
        self.sample(connected=False)
        self.assertEqual(self.check(self.staff.get(self.base + "/weight/latest"))["status"], "SCALE_DISCONNECTED")
        self.execute("CAPTURE_WEIGHT", 409, audit_loan_id=link["id"], target="EMPTY_PACKET")
        self.sample(timestamp=now() - timedelta(seconds=20), expect=422)
        reading = self.sample()
        capture = self.execute("CAPTURE_WEIGHT", audit_loan_id=link["id"], target="EMPTY_PACKET")
        path = self.processing(capture)
        self.upload(capture, path, expect=422, mime="image/png", reading_id=reading["reading_id"])
        captured = self.upload(capture, path, reading_id=reading["reading_id"])
        self.assertEqual(captured["result"]["verification_result"], "MATCH")
        self.assertEqual(captured["result"]["delta_g"], "-0.010")
        evidence = self.report + "/evidence/" + captured["result"]["evidence_id"]
        self.assertEqual(self.staff.get(evidence).content, JPEG)
        self.check(self.clients["b1"].get(evidence), 404)
        self.check(self.machine.get(evidence), 403)
        self.execute("CONFIRM_WEIGHT", audit_loan_id=link["id"], evidence_action_id=capture["action_id"], visual_result="MATCH")
        with connect() as conn:
            conn.execute("UPDATE call_weight_live SET received_at = clock_timestamp() - interval '8 seconds' WHERE call_id = %s",
                         (self.call_id,))
        self.assertEqual(self.check(self.staff.get(self.base + "/weight/latest"))["status"], "STALE")
        for _ in range(3):
            self.sample(weight="42.549", stable=None)
            time.sleep(.18)
        other = self.execute("CAPTURE_WEIGHT", audit_loan_id=link["id"], target="EMPTY_PACKET")
        path = self.processing(other)
        result = self.upload(other, path, reading_id=other["parameters"]["reading"]["reading_id"])["result"]
        self.assertEqual(result["stability"], "POLICY_STABLE")
        self.assertEqual(result["verification_result"], "DISCREPANCY")

    def test_audit_scan_multiple_loans_reconnect_and_report(self):
        first = self.make_loan("PACK-A")
        second = self.make_loan("PACK-B")
        self.make_loan("PACK-X", foreign=True)
        historical = self.make_loan("PACK-B", closed=True)
        self.activate()
        self.start_audit()
        for fields, result in [
            ({"barcode": "PACK-A", "printed_packet_number": "PACK-B", "packet_count": 1}, "IDENTIFIER_MISMATCH"),
            ({"packet_count": 2}, "MULTIPLE_PACKETS"),
            ({"packet_count": 1, "image_quality": "BLURRED"}, "BLURRED_IMAGE"),
            ({"packet_count": 0}, "NO_PACKET"),
            ({"packet_count": 1}, "UNRECOGNIZED_IDENTIFIER"),
            ({"barcode": "unknown", "packet_count": 1}, "BARCODE_ONLY"),
            ({"printed_packet_number": "PACK-X", "packet_count": 1}, "OCR_ONLY"),
        ]:
            with self.subTest(result=result), connect() as conn:
                record = scan_result(conn, self.users["a1"], Recognition(**fields))
                self.assertEqual(record["verification_result"], result)
                if result == "OCR_ONLY":
                    self.assertEqual(record["lookup_status"], "UNAUTHORIZED_BRANCH")
                    self.assertEqual(record["matches"], [])
                if result == "BARCODE_ONLY":
                    self.assertEqual(record["lookup_status"], "NO_LOAN")
        duplicate = {"action_type": "SCAN_PACKET", "request_id": str(uuid4())}
        command = self.check(self.staff.post(self.base + "/audit-actions", json=duplicate), 201)
        self.assertEqual(self.check(self.staff.post(self.base + "/audit-actions", json=duplicate), 201)["action_id"],
                         command["action_id"])
        self.check(self.staff.post(self.base + "/audit-actions", json={**duplicate, "action_type": "CAPTURE_EVIDENCE"}), 409)
        self.assertEqual(self.execute("SCAN_PACKET", 409)["detail"]["code"], "action_already_pending")
        path = self.processing(command)
        self.unavailable = True
        reconcile(self.call_id)
        self.pending(409)
        self.execute("CAPTURE_EVIDENCE", 409)
        self.unavailable = False
        reconcile(self.call_id)
        self.assertEqual(self.pending()[0]["status"], "PROCESSING")
        scan = self.upload(command, path, recognition={
            "barcode": "PACK-A", "printed_packet_number": "PACK-A", "packet_count": 1,
        })
        self.assertEqual(scan["result"]["verification_result"], "MATCH")
        link1 = self.check(self.staff.post(self.base + "/audit-loans", json={
            "loan_id": first, "scan_action_id": command["action_id"],
        }), 201)
        command2 = self.execute("SCAN_PACKET")
        scan2 = self.upload(command2, self.processing(command2), recognition={"qr_code": "PACK-B", "packet_count": 1})
        self.assertEqual(scan2["result"]["verification_result"], "QR_ONLY")
        self.assertEqual(scan2["result"]["lookup_status"], "MULTIPLE_HISTORICAL_MATCHES")
        self.assertEqual({m["loan_id"] for m in scan2["result"]["matches"]}, {second, historical})
        link2 = self.check(self.staff.post(self.base + "/audit-loans", json={
            "loan_id": second, "scan_action_id": command2["action_id"],
        }), 201)
        self.execute("VERIFY_COUNT", audit_loan_id=link1["id"], count=1)
        self.execute("COMPLETE_LOAN", audit_loan_id=link1["id"], decision="PASSED")
        self.execute("OBSERVATION", audit_loan_id=link2["id"], notes="Check packet seal")
        dangling = self.execute("CAPTURE_EVIDENCE", audit_loan_id=link2["id"])
        self.processing(dangling)
        self.action("a1", self.view("a1", self.active), "end")
        details = self.check(self.staff.get(self.report))
        self.assertEqual(details["audit"]["status"], "INCOMPLETE")
        self.assertEqual([link["status"] for link in details["loans"]], ["PASSED", "INCOMPLETE"])
        self.assertEqual(details["actions"][-1]["status"], "CANCELLED")
        self.pending(409)
        first_report = self.staff.get(self.report + "/report.pdf?version=1")
        self.assertEqual(first_report.status_code, 200)
        first_text = " ".join(page.extract_text() for page in PdfReader(io.BytesIO(first_report.content)).pages)
        self.assertIn(first, first_text)
        self.assertIn("Check packet seal", first_text)
        amended = {"request_id": str(uuid4()), "notes": "Correction: seal inspected manually"}
        self.assertEqual(self.check(self.staff.post(self.report + "/amendments", json=amended), 201)["version"], 2)
        self.assertEqual(self.check(self.staff.post(self.report + "/amendments", json=amended), 201)["version"], 2)
        pdf = self.staff.get(self.report + "/report.pdf?version=2&download=true")
        second_text = " ".join(page.extract_text() for page in PdfReader(io.BytesIO(pdf.content)).pages)
        self.assertIn("Correction: seal inspected manually", re.sub(r"\s+", " ", second_text))
        self.assertNotIn("Correction:", first_text)


    def test_audit_station_restart_reuses_original_capture(self):
        loan = self.make_loan("MACHINE-PACKET")
        self.activate()
        self.start_audit()
        calls = {"snapshots": 0, "uploads": 0}

        def request(method, path, *, json_body=None, metadata=None, image=None):
            args = {}
            if metadata is not None:
                calls["uploads"] += 1
                if calls["uploads"] == 1:
                    raise OSError("simulated connection lost before upload")
                args = {"data": {"metadata": json.dumps(metadata)},
                        "files": {"image": ("capture.jpg", image, "image/jpeg")}}
            elif json_body is not None:
                args = {"json": json_body}
            response = self.machine.request(method, PREFIX + path, **args)
            if response.status_code >= 300:
                raise StationError(response.status_code, response.json()["detail"])
            return response.json() if response.content else None

        def snapshot():
            calls["snapshots"] += 1
            return SimpleNamespace(shape=(120, 160, 3)), {"captured_at": now().isoformat(), "sequence": 8}

        def scan(frame, check_active):
            check_active()
            return {"status": "BARCODE_ONLY", "barcode": "MACHINE-PACKET", "detections": [{}]}

        machine = SimpleNamespace(snapshot_frame=snapshot)
        scanner = SimpleNamespace(scan=scan)
        scale = SimpleNamespace(snapshot=lambda: {
            "capture_allowed": True, "reading_at": now().isoformat(), "raw": "ST, GS, +42.550g", "reading_id": 62,
        })
        cv = SimpleNamespace(IMWRITE_JPEG_QUALITY=1,
                             imencode=lambda *args: (True, SimpleNamespace(tobytes=lambda: JPEG)))
        with tempfile.TemporaryDirectory() as directory, patch.dict(sys.modules, {"cv2": cv}):
            journal = str(Path(directory) / "station.sqlite")
            agent = AuditAgent(request, lambda call, gen: (call, gen) == (self.call_id, self.generation),
                               machine, scale, scanner, journal)
            agent.telemetry(self.call_id, self.generation)
            agent.telemetry(self.call_id, self.generation)
            latest = self.check(self.staff.get(self.base + "/weight/latest"))
            self.assertEqual(latest["reading"]["precision"], 3)
            self.assertIs(latest["reading"]["stable"], True)
            scan_action = self.execute("SCAN_PACKET")
            with self.assertRaises(OSError):
                agent.poll(self.call_id, self.generation)
            self.assertEqual(self.pending()[0]["status"], "PROCESSING")
            restarted = AuditAgent(request, agent.owns_active_lease, machine, scale, scanner, journal)
            restarted.poll(self.call_id, self.generation)
            restarted.poll(self.call_id, self.generation)
        self.assertEqual(calls, {"snapshots": 1, "uploads": 2})
        actions = self.check(self.staff.get(self.base + "/audit-actions"))
        self.assertEqual(actions[0]["result"]["matches"][0]["loan_id"], loan)
        expired = self.execute("CAPTURE_EVIDENCE")
        with connect() as conn:
            conn.execute("UPDATE remote_audit_actions SET expires_at = now() - interval '1 second' WHERE action_id = %s",
                         (expired["action_id"],))
        self.assertEqual(self.pending(), [])
        self.check(self.machine.post(self.base + "/audit-actions/" + expired["action_id"] + "/status", json={
            "reservation_generation": self.generation, "status": "RECEIVED",
        }), 410)
        link = self.check(self.staff.post(self.base + "/audit-loans", json={
            "loan_id": loan, "scan_action_id": scan_action["action_id"],
        }), 201)
        self.execute("VERIFY_HALLMARK", audit_loan_id=link["id"], visual_result="MATCH", notes="Hallmark visible")
        self.execute("COMPLETE_LOAN", audit_loan_id=link["id"], decision="PASSED")
        body = {"request_id": str(uuid4()), "decision": "PASSED", "notes": "Verified"}
        for _ in range(2):
            self.assertEqual(self.check(self.staff.post(self.report + "/complete", json=body))["status"], "PASSED")
        detail = self.check(self.staff.get(self.report))
        self.assertEqual([v["version"] for v in detail["versions"]], [1])


if __name__ == "__main__":
    names = [name for name in unittest.defaultTestLoader.getTestCaseNames(RemoteAuditTest) if name.startswith("test_audit_")]
    run = unittest.TextTestRunner(verbosity=2).run(unittest.TestSuite(RemoteAuditTest(name) for name in names))
    raise SystemExit(not run.wasSuccessful())
