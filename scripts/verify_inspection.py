#!/usr/bin/env python3
"""Exercise Inspection with an isolated LOS database and simulated local health."""
import argparse
import json
import os
import secrets
import sqlite3
import subprocess
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from zoneinfo import ZoneInfo

import httpx
import psycopg

from station_sim import poll, read_env, station_client
from verify_milestone import check, login, other_branch
from verify_release import backend, capture_payload, draft, server, test_database, upload

UTC = timezone.utc


@contextmanager
def local_health():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            assert self.path == "/api/health"
            body = json.dumps(self.server.health).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", len(body))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
        thread = Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            yield http
        finally:
            http.shutdown()
            thread.join()


def health(scale=None, camera=True):
    if scale is None:
        scale = {"serial_connected": True, "capture_trigger": "scale_button"}
    return {"ok": True, "camera": {"connected": camera, "preview_ready": camera}, "scale": scale}


def verify(settings, station_app, state):
    station_id = settings["LOS_STATION_ID"]
    branch_code = settings["LOS_BRANCH_CODE"]
    path = f"inspection/stations/{station_id}"
    database = state / "app.db"
    outbox = state / "outbox.sqlite3"
    branch_day = datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat()
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE captures (id TEXT, captured_at TEXT, customer_name TEXT)")
        db.executemany("INSERT INTO captures VALUES (?, ?, 'private fixture')",
                       [(key, datetime.now(UTC).isoformat()) for key in ("jewel", "tare_pledge")])

    def pairing_env():
        env = {key: value for key, value in os.environ.items() if not key.startswith("EMBSYS_LOS_")}
        return env | {"XDG_CONFIG_HOME": str(state / "config")}

    def run_agent(port, *, success=True):
        command = [sys.executable, str(station_app / "scripts/inspection_agent.py"), "--once",
                   "--port", str(port), "--database", str(database), "--state", str(outbox)]
        result = subprocess.run(command, env=pairing_env(), capture_output=True, text=True, timeout=15)
        assert result.returncode == (0 if success else 1), result.stderr

    with local_health() as local:
        port = local.server_port
        local.health = health()
        with server(settings) as url, httpx.Client(base_url=url + "/api/v1/") as staff, httpx.Client(base_url=url + "/api/v1/") as admin, station_client(
            url, station_id, settings["LOS_STATION_TOKEN"],
        ) as machine:
            profile = state / "fixture-station.json"
            profile.write_text(json.dumps({
                "url": url, "station_id": station_id, "branch_code": branch_code,
                "token": settings["LOS_STATION_TOKEN"],
            }))
            setup = station_app / "scripts/setup_los_station.py"
            subprocess.run([sys.executable, str(setup), "--profile", str(profile)],
                           env=pairing_env(), check=True, capture_output=True)
            check(staff.get(path), 401)
            login(staff, settings["LOS_STAFF_USERNAME"], settings["LOS_STAFF_PASSWORD"])
            login(admin, "super.admin", settings["LOS_SUPER_ADMIN_PASSWORD"])
            with other_branch(settings) as (branch, foreign_station, _, username, password), httpx.Client(
                base_url=url + "/api/v1/",
            ) as foreign:
                login(foreign, username, password, native=True)
                check(foreign.get("inspection/stations", params={"branch_code": branch_code}), 403)
                check(foreign.get(path), 403)
                check(foreign.post(path + "/service", json={"note": "Invalid branch"}), 403)
                check(staff.get("inspection/stations"), 403)
                check(staff.get(path), 403)
                rows = check(admin.get("inspection/stations", params={"branch_code": branch}), 200).json()
                assert [row["id"] for row in rows] == [foreign_station]
                check(admin.get(f"inspection/stations/{foreign_station}"), 200)
            check(machine.get(url + "/api/v1/" + path), 401)
            check(staff.get("station/inspection"), 401)
            check(staff.post("station/inspection/samples", json={"samples": []}), 401)
            check(machine.post("inspection/samples", json={"samples": [{
                "sampled_at": datetime.now(UTC).isoformat(),
                "checks": {"application": "ok", "camera": "ok", "scale": "ok"},
                "customer_name": "unexpected field",
            }]}), 422)

            run_agent(port)
            rows = check(admin.get("inspection/stations", params={"branch_code": branch_code}), 200).json()
            row = next(row for row in rows if row["id"] == station_id)
            assert row["checks"] == {"application": "ok", "scale": "waiting", "camera": "ok"}
            assert row["connection"] == "online" and row["sampled_at"] and row["last_seen_at"]
            assert row["daily_captures"] == {"day": branch_day, "jewellery": 1, "tare": 1}
            assert "private fixture" not in json.dumps(row)

            loan = draft(staff, settings, "Synthetic inspection assignment")
            check(staff.post(f"loans/{loan}/capture-jewellery"), 200)
            job = check(machine.get("inspection"), 200).json()["job"]
            assert job["status"] == "queued" and job["operation"] == "capture_jewellery"
            assert set(job) == {"job_id", "operation", "status", "reset_pending"}
            check(machine.post(f"jobs/{job['job_id']}/acknowledge"), 200)
            check(admin.post(path + "/service", json={"note": "   "}), 422)
            due = (datetime.now(UTC).date() + timedelta(days=7)).isoformat()
            check(admin.post(path + "/service", json={"note": "Cleaned camera lens", "next_due_date": due}), 201)

            with psycopg.connect(settings["LOS_DATABASE_URL"]) as db:
                db.execute("UPDATE station_inspection_heartbeats SET received_at = now() - interval '90 seconds' WHERE station_id = %s",
                           (station_id,))
                db.execute("UPDATE station_inspection_connections SET occurred_at = now() - interval '90 seconds' WHERE station_id = %s",
                           (station_id,))
            stale = check(admin.get(path, params={"check_type": "connection"}), 200).json()
            assert stale["station"]["connection"] == "stale"
            assert stale["events"][0]["state"] == "stale"
            assert stale["station"]["job_status"] == "acknowledged"
            assert check(machine.get("inspection"), 200).json()["job"]["job_id"] == job["job_id"]

        # LOS is stopped here. The agent retains health reports and sends them on recovery.
        local.health = health({"serial_connected": False}, camera=False)
        run_agent(port, success=False)
        local.health = {"ok": False}
        run_agent(port, success=False)
        with sqlite3.connect(outbox) as db:
            assert db.execute("SELECT count(*) FROM pending").fetchone()[0] == 2
        local.health = health({"serial_connected": True, "reading_at": datetime.now(UTC).isoformat()})
        with server(settings, port=int(url.rsplit(":", 1)[-1])) as recovered, httpx.Client(base_url=recovered + "/api/v1/") as staff, httpx.Client(base_url=recovered + "/api/v1/") as admin, station_client(
            recovered, station_id, settings["LOS_STATION_TOKEN"],
        ) as machine:
            login(staff, settings["LOS_STAFF_USERNAME"], settings["LOS_STAFF_PASSWORD"])
            login(admin, "super.admin", settings["LOS_SUPER_ADMIN_PASSWORD"])
            run_agent(port)
            with sqlite3.connect(outbox) as db:
                assert db.execute("SELECT count(*) FROM pending").fetchone()[0] == 0
            history = check(admin.get(path), 200).json()
            assert history["station"]["connection"] == "online"
            assert history["station"]["checks"] == {"application": "ok", "scale": "ok", "camera": "ok"}
            assert history["service"][0]["note"] == "Cleaned camera lens" and history["service"][0]["next_due_date"] == due
            assert check(machine.post("check-in"), 200).json()["job"]["job_id"] == job["job_id"]
            for kind in ("application", "camera", "scale", "connection"):
                events = check(admin.get(path, params={
                    "check_type": kind, "from_date": branch_day, "to_date": branch_day,
                }), 200).json()["events"]
                assert events and all(event["check_type"] == kind for event in events)
                assert events[0]["state"] == ("online" if kind == "connection" else "ok")
                assert any(event["state"] == ("stale" if kind == "connection" else "fault") for event in events)
            assert check(admin.get(path, params={"to_date": "2000-01-01"}), 200).json()["events"] == []
            csv_path = state / "stations.csv"
            fleet_id = "FLEET-002"
            csv_path.write_text(f"station_id,branch_code,name\n{fleet_id},{branch_code},Fleet station\n")
            output = state / "pairing-files"
            command, options = backend(settings, "los.register_stations", str(csv_path),
                                       "--url", recovered, "--output", str(output))
            subprocess.run(command, **options, check=True)
            profile = output / f"station-{fleet_id}.json"
            second_token = json.loads(profile.read_text())["token"]
            assert second_token != settings["LOS_STATION_TOKEN"]
            assert profile.stat().st_mode & 0o077 == 0
            subprocess.run([sys.executable, str(setup), "--profile", str(profile)],
                           env=pairing_env(), check=True, capture_output=True)
            fleet_loan = draft(staff, settings, "Synthetic fleet routing")
            route = f"loans/{fleet_loan}/capture-jewellery"
            check(staff.post(route), 409)
            with other_branch(settings) as (_, other_station, *credentials):
                check(staff.post(route, json={"station_id": other_station}), 404)
            assigned = check(staff.post(route, json={"station_id": fleet_id}), 200).json()["job"]
            assert assigned["station_id"] == fleet_id
            check(staff.post(route, json={"station_id": station_id}), 409)
            with station_client(recovered, fleet_id, second_token) as second:
                assert check(second.post("check-in"), 200).json()["job"]["job_id"] == assigned["job_id"]
                check(machine.post(f"jobs/{assigned['job_id']}/acknowledge"), 404)
                assert poll(second)["status"] == "completed"
                for operation in ("pledge", "release"):
                    tare_route = f"loans/{fleet_loan}/capture-{operation}-tare"
                    tare = check(staff.post(tare_route), 200).json()["job"]
                    assert tare["station_id"] == fleet_id
                    tare_path = f"jobs/{tare['job_id']}"
                    tare = check(second.post(tare_path + "/acknowledge"), 200).json()["job"]
                    manifest, files = capture_payload(tare, "000002", operation)
                    check(upload(second, tare_path, manifest, files), 200)
                check(staff.post(f"loans/{fleet_loan}/close", json={"confirmed": True}), 200)
            assert check(machine.post("check-in"), 200).json()["job"]["job_id"] == job["job_id"]
    print("Verified fleet pairing and routing, branch permissions, dated device faults, stale reporting, outage replay and service records.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--station-app", type=Path, required=True)
    args = parser.parse_args()
    config = read_env() | {"LOS_SUPER_ADMIN_PASSWORD": secrets.token_urlsafe(24)}
    with test_database(config) as settings, TemporaryDirectory() as state:
        for command in (("alembic", "upgrade", "head"), ("los.seed",)):
            args_, options = backend(settings, *command)
            subprocess.run(args_, **options, check=True)
        verify(settings, args.station_app.resolve(), Path(state))


if __name__ == "__main__":
    main()
