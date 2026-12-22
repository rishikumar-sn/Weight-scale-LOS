#!/usr/bin/env python3
"""HTTP, WebSocket and transactional regression tests on a disposable PostgreSQL database."""
import os
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from livekit import api

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from los import call_media
from los.auth import digest
from los.call_runtime import reconcile
from los.db import connect
from los.main import app

PREFIX = "/api/v1"
CALLS = PREFIX + "/calls"


class LiveCallsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not os.getenv("LOS_CALL_TEST_DATABASE_URL"):
            raise RuntimeError("Set LOS_CALL_TEST_DATABASE_URL to a migrated disposable database.")
        cls.settings = patch.dict(os.environ, {
            "LOS_DATABASE_URL": os.environ["LOS_CALL_TEST_DATABASE_URL"],
            "LIVE_CALLS_ENABLED": "1",
            "LIVEKIT_URL": "wss://livekit.example.test",
            "LIVEKIT_API_URL": "http://127.0.0.1:7880",
            "LIVEKIT_API_KEY": "test-key",
            "LIVEKIT_API_SECRET": "disposable-tests-only-secret-00000000000000",
            "CALL_RING_TIMEOUT_SECONDS": "30",
        })
        cls.settings.start()

    @classmethod
    def tearDownClass(cls):
        cls.settings.stop()

    def setUp(self):
        tag = uuid4().hex[:10]
        self.a, self.b = [f"TEST-{branch}-{tag}" for branch in ("A", "B")]
        self.station_a, self.station_b = [f"machine-{branch}-{tag}" for branch in ("A", "B")]
        self.users = {}
        self.clients = {}
        self.mock = patch.object(call_media, "run", side_effect=self.media)
        self.mock.start()
        self.addCleanup(self.mock.stop)
        self.participants = []
        self.unavailable = False
        with connect() as conn:
            for branch, station in [(self.a, self.station_a), (self.b, self.station_b)]:
                conn.execute("INSERT INTO branches (code,name,timezone) VALUES (%s,%s,'Asia/Kolkata')",
                             (branch, branch))
                credential = uuid4().hex
                conn.execute("INSERT INTO stations (id,branch_code,name,credential_hash) VALUES (%s,%s,%s,%s)",
                             (station, branch, station, digest(credential)))
                self.clients[station] = TestClient(app, headers={
                    "X-Station-ID": station, "Authorization": f"Bearer {credential}",
                })
            for name, branch in [("a1", self.a), ("a2", self.a), ("b1", self.b), ("super", None)]:
                credential = uuid4().hex
                role = "branch_admin" if branch else "super_admin"
                user = conn.execute("""
                    INSERT INTO staff (username,name,password_hash,role) VALUES (%s,%s,'unused',%s) RETURNING id
                """, (f"{name}-{tag}", name, role)).fetchone()["id"]
                self.users[name] = user
                if branch:
                    conn.execute("INSERT INTO staff_branches VALUES (%s,%s)", (user, branch))
                conn.execute("""
                    INSERT INTO staff_sessions VALUES (%s,%s,now() + interval '1 hour')
                """, (digest(credential), user))
                self.clients[name] = TestClient(app, cookies={"embsys_session": credential})
        for station in [self.station_a, self.station_b]:
            self.check(self.clients[station].post(CALLS + "/capabilities", json={
                "media_mode": "backend_camera", "local_idle": True,
            }))

    def media(self, action, call=None):
        if self.unavailable:
            raise call_media.MediaUnavailable()
        if action == "inspect":
            return self.participants
        return None

    def check(self, response, code=200):
        self.assertEqual(response.status_code, code, response.text)
        return response.json() if response.content else None

    def create(self, user="a1", station=None, target="station", key=None, expected=201):
        body = {"target_type": target, "client_request_id": key or str(uuid4())}
        if target == "station":
            body["station_id"] = station or self.station_a
        return self.check(self.clients[user].post(CALLS, json=body), expected)

    def action(self, user, call, name, expected=200, key=None):
        return self.check(self.clients[user].post(f"{CALLS}/{call['call_id']}/{name}", json={
            "expected_version": call["state_version"], "client_request_id": key or str(uuid4()),
        }), expected)

    def view(self, user, call, action="", code=200):
        return self.check(self.clients[user].get(f"{CALLS}/{call['call_id']}{action}"), code)

    def confirm(self, station, call, operation):
        view = self.view(station, call)
        return self.check(self.clients[station].post(f"{CALLS}/{call['call_id']}/{operation}", json={
            "reservation_generation": view["reservation_generation"], "local_idle": True,
        }))

    def test_branch_permissions_and_outgoing(self):
        self.assertEqual([row["station_id"] for row in self.check(self.clients["a1"].get(CALLS + "/recipients"))],
                         [self.station_a])
        self.create(station=self.station_b, expected=403)
        first = self.create("super", self.station_b)
        self.view("a1", first, code=404)
        self.view(self.station_a, first, code=404)
        second = self.create("a1")
        self.assertEqual(second["status"], "RINGING")
        self.assertEqual(second["branch_id"], self.a)
        self.action(self.station_a, second, "accept", expected=409)
        self.confirm(self.station_a, second, "local-ready")
        confirmed = self.action(self.station_a, second, "accept")
        self.assertEqual(confirmed["accepted_user_id"], self.users["a1"])

    def test_group_accept_race_and_decline(self):
        call = self.create(self.station_a, target="branch_admin")
        self.action("b1", call, "accept", expected=404)
        self.assertTrue(self.view("a1", call)["can_answer"])
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.clients[user].post, f"{CALLS}/{call['call_id']}/accept", json={
                "expected_version": 1, "client_request_id": str(uuid4()),
            }) for user in ("a1", "a2")]
            self.assertEqual(sorted(f.result().status_code for f in futures), [200, 409])
        self.assertIn(self.view(self.station_a, call)["accepted_user_id"], [self.users["a1"], self.users["a2"]])
        self.action("a1", self.view("a1", call), "accept", expected=409)
        second = self.create(self.station_b, target="super_admin")
        self.action("b1", second, "accept", expected=403)
        self.assertEqual(self.action("super", second, "accept")["accepted_user_id"], self.users["super"])

    def test_invitation_dismissal_and_notification_read(self):
        call = self.create(self.station_a, target="branch_admin")
        first = self.check(self.clients["a1"].get(CALLS + "/notifications"))
        self.assertEqual(first["unread"], 1)
        self.check(self.clients["a2"].post(CALLS + "/notifications/" + first["items"][0]["id"] + "/read"), 404)
        self.check(self.clients["a1"].post(CALLS + "/notifications/" + first["items"][0]["id"] + "/read"), 204)
        self.assertEqual(self.check(self.clients["a1"].get(CALLS + "/notifications"))["unread"], 0)
        self.assertEqual(self.action("a1", call, "reject")["status"], "RINGING")
        self.assertFalse(self.view("a1", call)["can_answer"])
        self.assertTrue(self.view("a2", call)["can_answer"])
        self.assertEqual(self.action("a2", call, "reject")["end_reason"], "all_declined")
        self.check(self.clients["a2"].post(CALLS + "/notifications/read-all"), 204)

    def test_idempotency_expiry_and_call_again(self):
        key = str(uuid4())
        first = self.create(key=key)
        self.assertEqual(first["call_id"], self.create(key=key)["call_id"])
        requested_at = datetime.fromisoformat(first["requested_at"])
        self.assertEqual(requested_at.utcoffset().total_seconds(), 0)
        ring = datetime.fromisoformat(first["expires_at"]) - requested_at
        self.assertAlmostEqual(ring.total_seconds(), 30, delta=.05)
        cancel_key = str(uuid4())
        self.assertEqual(self.action("a1", first, "cancel", key=cancel_key)["status"], "CANCELLED")
        self.assertEqual(self.action("a1", first, "cancel", key=cancel_key)["state_version"], 2)
        self.create(expected=409)
        self.confirm(self.station_a, first, "cleanup-complete")
        second = self.create()
        self.assertNotEqual(first["call_id"], second["call_id"])
        with connect() as conn:
            conn.execute("UPDATE video_call_sessions SET expires_at = now() - interval '1 second' WHERE id = %s",
                         (second["call_id"],))
        self.action(self.station_a, second, "accept", expected=410)
        self.assertEqual(self.view("a1", second)["status"], "MISSED")

    def test_token_scope_and_media_recovery(self):
        call = self.create(self.station_a, target="branch_admin")
        token_path = f"{CALLS}/{call['call_id']}/media-token"
        body = {"participant_role": "los_ui"}
        self.check(self.clients["a1"].post(token_path, json=body), 403)
        self.confirm(self.station_a, call, "local-ready")
        key = str(uuid4())
        accepted = self.action("a1", call, "accept", key=key)
        self.assertEqual(self.action("a1", call, "accept", key=key)["state_version"], 2)
        self.assertEqual(accepted["status"], "CONNECTING")
        self.check(self.clients["a1"].post(token_path, json=body), 503)
        self.check(self.clients["a2"].post(token_path, json=body), 403)
        reconcile(call["call_id"])
        grant = self.check(self.clients["a1"].post(token_path, json=body))
        claims = api.TokenVerifier().verify(grant["token"])
        self.assertEqual(claims.identity, f"los:{self.users['a1']}")
        self.assertEqual(claims.video.can_publish_sources, ["microphone"])
        self.assertFalse(claims.video.can_publish_data)
        station_url = f"{CALLS}/{call['call_id']}/media-status"
        sources = {"los_ui": api.TrackSource.MICROPHONE, "station_ui": api.TrackSource.MICROPHONE,
                   "station_camera": api.TrackSource.CAMERA}
        for role in sources:
            client = self.clients["a1" if role == "los_ui" else self.station_a]
            self.check(client.post(station_url, json={"participant_role": role,
                "connection_state": "connected", "audio_ready": True, "video_ready": True}))
        reconcile(call["call_id"])
        self.assertEqual(self.view("a1", call)["status"], "CONNECTING")
        with connect() as conn:
            record = conn.execute("SELECT * FROM video_call_sessions WHERE id = %s", (call["call_id"],)).fetchone()
        self.participants = [
            api.ParticipantInfo(identity=identity, state=api.ParticipantInfo.ACTIVE,
                                tracks=[api.TrackInfo(source=sources[role], muted=True)])
            for role, (identity, _) in call_media.roles(record).items()
        ]
        reconcile(call["call_id"])
        active = self.view("a1", call)
        self.assertEqual(active["status"], "ACTIVE")
        with TestClient(app, cookies=dict(self.clients["a1"].cookies)) as restarted:
            response = restarted.get(CALLS + "/current")
            self.assertEqual(self.check(response)["status"], "ACTIVE")
        self.unavailable = True
        reconcile(call["call_id"])
        self.assertEqual(self.view("a1", call)["status"], "RECONNECTING")
        self.unavailable = False
        reconcile(call["call_id"])
        active = self.view("a1", call)
        self.assertEqual(active["status"], "ACTIVE")
        self.assertEqual(self.action("a1", active, "end")["status"], "ENDING")
        reconcile(call["call_id"])
        self.check(self.clients["a1"].post(token_path, json=body), 409)
        self.create(expected=409)
        reconcile(call["call_id"])
        self.create(expected=409)
        self.confirm(self.station_a, call, "cleanup-complete")
        self.create()

    def test_administrator_cannot_accept_two_calls(self):
        first = self.create(self.station_a, target="super_admin")
        second = self.create(self.station_b, target="super_admin")
        self.action("super", first, "accept")
        denied = self.action("super", second, "accept", expected=409)
        self.assertEqual(denied["detail"]["code"], "administrator_busy")
        self.assertEqual(self.view(self.station_b, second)["status"], "RINGING")

    def test_connection_timeout_keeps_reservation(self):
        call = self.create(self.station_a, target="branch_admin")
        self.action("a1", call, "accept")
        with connect() as conn:
            conn.execute("UPDATE video_call_sessions SET deadline_at = now() - interval '1 second' WHERE id = %s",
                         (call["call_id"],))
        reconcile(call["call_id"])
        reconcile(call["call_id"])
        failed = self.view(self.station_a, call)
        self.assertEqual(failed["status"], "FAILED")
        self.assertEqual(failed["end_reason"], "connect_timeout")
        self.assertTrue(failed["cleanup_required"])
        reconcile(call["call_id"])
        self.create(expected=409)
        self.confirm(self.station_a, call, "cleanup-complete")
        self.create()

    def test_media_unavailable_and_offline(self):
        self.unavailable = True
        self.assertEqual(self.create(expected=503)["detail"]["code"], "media_unavailable")
        self.unavailable = False
        with connect() as conn:
            conn.execute("UPDATE stations SET call_seen_at = now() - interval '31 seconds' WHERE id = %s",
                         (self.station_a,))
        self.assertEqual(self.create(expected=409)["detail"]["code"], "machine_offline")

    def test_capture_race_and_retained_queue(self):
        branch = self.clients["a1"]
        loan = self.check(branch.post(PREFIX + "/loans", data={
            "branch_code": self.a, "customer_name": "Synthetic regression", "declared_piece_count": 1,
        }), 201)
        start = PREFIX + f"/loans/{loan['loan_id']}/capture-jewellery"
        with ThreadPoolExecutor(max_workers=2) as pool:
            capture = pool.submit(branch.post, start)
            ring = pool.submit(self.clients["a2"].post, CALLS, json={
                "target_type": "station", "station_id": self.station_a, "client_request_id": str(uuid4()),
            })
            capture, ring = capture.result(), ring.result()
        if capture.status_code == 200:
            self.check(ring, 409)
        else:
            self.check(capture, 409)
            call = self.check(ring, 201)
            self.action("a2", call, "cancel")
            self.confirm(self.station_a, call, "cleanup-complete")
            capture = branch.post(start)
        job = self.check(capture)["job"]
        self.create(expected=409)
        machine = self.clients[self.station_a]
        self.assertEqual(self.check(machine.post(PREFIX + "/station/check-in"))["job"]["job_id"], job["job_id"])
        self.check(machine.post(PREFIX + f"/station/jobs/{job['job_id']}/acknowledge"))
        self.check(branch.post(PREFIX + f"/loans/{loan['loan_id']}/jobs/{job['job_id']}/cancel"))
        self.create(expected=409)
        self.check(machine.post(PREFIX + f"/station/jobs/{job['job_id']}/acknowledge-cancellation"))
        self.create()

    def test_websocket_reload_and_worker_restart(self):
        client = self.clients["a1"]
        with client.websocket_connect(CALLS + "/events", headers={"Origin": "http://testserver"}) as ws:
            self.assertEqual(ws.receive_json()["type"], "connection.ready")
            call = self.create(self.station_a, target="branch_admin")
            for _ in range(6):
                message = ws.receive_json()
                if message["type"] == "call.incoming":
                    break
            self.assertEqual(message["call_id"], call["call_id"])
        with client.websocket_connect(CALLS + "/events") as ws:
            self.assertEqual(ws.receive_json()["type"], "connection.ready")
            self.assertEqual(self.check(client.get(CALLS + "/current"))["call_id"], call["call_id"])
        with connect() as conn:
            conn.execute("UPDATE video_call_sessions SET expires_at = now() - interval '1 second' WHERE id = %s",
                         (call["call_id"],))
        with TestClient(app):
            for _ in range(20):
                if self.view("a1", call)["status"] == "MISSED":
                    break
                time.sleep(.1)
            self.assertEqual(self.view("a1", call)["status"], "MISSED")

    def test_feature_disabled_preserves_station_checkin(self):
        with patch.dict(os.environ, {"LIVE_CALLS_ENABLED": "0"}):
            self.assertFalse(self.check(self.clients["a1"].get(CALLS + "/config"))["enabled"])
            self.assertEqual(self.create(expected=503)["detail"]["code"], "calls_disabled")
            self.check(self.clients[self.station_a].post(PREFIX + "/station/check-in"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
