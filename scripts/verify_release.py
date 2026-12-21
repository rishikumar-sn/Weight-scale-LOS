#!/usr/bin/env python3
"""Run jewellery, pledge and release regressions against a temporary LOS database."""
import json
import os
import secrets
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from io import BytesIO
from pathlib import Path
from threading import Barrier
from urllib.parse import urlsplit, urlunsplit

import httpx
import psycopg
from psycopg import sql
from pypdf import PdfReader
from reportlab.pdfgen import canvas

from station_sim import jewellery_image, payload, poll, read_env, station_client
from verify_milestone import check, digest, exercise, login, other_branch, result_for

ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def test_database(settings):
    database = "los_release_test_" + secrets.token_hex(6)
    url = urlsplit(settings["LOS_DATABASE_URL"])
    admin_url = urlunsplit(url._replace(path="/postgres"))
    test_url = urlunsplit(url._replace(path="/" + database))
    name = sql.Identifier(database)
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(name))
        try:
            yield settings | {"LOS_DATABASE_URL": test_url}
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(name))


def backend(settings, *args):
    return [sys.executable, "-m", *args], {
        "cwd": ROOT / "backend",
        "env": os.environ | settings | {"LOS_WEB_DIR": str(ROOT / "frontend" / "dist")},
    }


@contextmanager
def server(settings, port=0):
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", port))
        listener.listen()
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        command, options = backend(settings, "uvicorn", "los.main:app", "--fd", str(listener.fileno()), "--no-access-log")
        with subprocess.Popen(command, **options, pass_fds=(listener.fileno(),)) as process:
            listener.close()
            try:
                for _ in range(50):
                    if process.poll() is not None:
                        raise RuntimeError("Test LOS exited during startup.")
                    try:
                        if httpx.get(url + "/api/v1/health", timeout=0.5).is_success:
                            break
                    except httpx.RequestError:
                        pass
                    time.sleep(0.1)
                else:
                    raise RuntimeError("Test LOS did not become healthy.")
                yield url
            finally:
                process.terminate()


def draft(staff, settings, name):
    return check(staff.post("loans", data={
        "branch_code": settings["LOS_BRANCH_CODE"], "customer_name": name, "declared_piece_count": "1",
    }), 201).json()["loan_id"]


def detail(staff, loan_id):
    return check(staff.get(f"loans/{loan_id}"), 200).json()


def evidence(staff, path):
    return check(staff.get(path.removeprefix("/api/v1/")), 200).content


def capture_payload(job, packet, operation):
    photo = operation + "_photo"
    return {
        "confirmed": True, "verification_result": "MATCH", "weight_g": 70.41 if operation == "pledge" else 13.125,
        "captured_at": "2026-12-04T08:01:02Z" if operation == "pledge" else "2026-12-04T17:02:09+08:00",
        "packet_id": packet, "barcode": packet,
        "printed_packet_number": packet, "photo": photo,
    }, {photo: (photo + ".png", jewellery_image(f"{operation} {job['loan_id']}", [1]), "image/png")}


def upload(machine, path, manifest, files):
    return machine.post(path + "/result", data={"manifest": json.dumps(manifest)}, files=files)


def add_station_pdf(manifest, files, operation):
    output = BytesIO()
    pdf = canvas.Canvas(output, invariant=True)
    pdf.drawString(45, 800, f"Station report updated after {operation} tare")
    pdf.save()
    content = output.getvalue()
    manifest["station_pdf"] = "station_report"
    files["station_report"] = (f"{operation}.pdf", content, "application/pdf")
    return content


def cancel_capture(staff, machine, loan_id, other_loan, operation, *, acknowledged, staff_reset=False):
    base = f"loans/{loan_id}"
    capture_route = "capture-jewellery" if operation == "capture_jewellery" else f"capture-{operation}-tare"
    start = base + "/" + capture_route
    job = check(staff.post(start), 200).json()["job"]
    job_id = job["job_id"]
    path = f"jobs/{job_id}"
    confirm_idle = base + f"/{path}/confirm-station-idle"
    assert check(machine.post("check-in"), 200).json()["job"] == job
    check(staff.post(f"loans/{other_loan}/jobs/{job_id}/cancel"), 404)
    if acknowledged:
        job = check(machine.post(path + "/acknowledge"), 200).json()["job"]
        check(staff.post(confirm_idle, json={"confirmed": True}), 409)
    cancel = base + f"/jobs/{job_id}/cancel"
    response = check(staff.post(cancel), 200).json()
    cancelled = response["job"]
    assert not response["reused"] and cancelled["status"] == "cancelled"
    assert cancelled["reset_pending"] == acknowledged
    assert check(staff.post(cancel), 200).json() == dict(response, reused=True)
    assert check(machine.post(path + "/acknowledge"), 200).json()["job"] == cancelled
    assert check(machine.post("check-in"), 200).json()["cancellation"] == (cancelled if acknowledged else None)
    assert check(machine.post("check-in"), 200).json()["job"] is None
    captured_job = dict(job, acknowledged_at=job["acknowledged_at"] or job["created_at"])
    manifest, files = (payload(captured_job) if operation == "capture_jewellery"
                       else capture_payload(captured_job, "000123", operation))
    check(upload(machine, path, manifest, files), 410)
    current = detail(staff, loan_id)
    assert current["status"] == ("active" if operation == "release" else "draft")
    capture = current if operation == "capture_jewellery" else current[operation]
    assert capture["result"] is None
    if operation == "capture_jewellery":
        row, = check(staff.get("loans", params={"q": loan_id}), 200).json()["loans"]
        assert (row["loan_id"], row["status"], row["job_status"]) == (loan_id, "draft", "cancelled")
    if acknowledged:
        station, = check(staff.get("stations"), 200).json()
        assert station["job_id"] == job_id and station["reset_pending"]
        assert "resetting" in check(staff.post(start), 409).json()["detail"]
        check(staff.post(f"loans/{other_loan}/{capture_route}"), 409)
        if staff_reset:
            check(staff.post(confirm_idle, json={"confirmed": False}), 422)
            check(staff.post(f"loans/{other_loan}/{path}/confirm-station-idle", json={"confirmed": True}), 404)
            reset = check(staff.post(confirm_idle, json={"confirmed": True}), 200).json()["job"]
            assert check(staff.post(confirm_idle, json={"confirmed": True}), 200).json()["job"] == reset
        else:
            reset = check(machine.post(path + "/acknowledge-cancellation"), 200).json()["job"]
        assert reset["station_reset_at"] and not reset["reset_pending"]
        assert check(machine.post(path + "/acknowledge-cancellation"), 200).json()["job"] == reset
    assert check(machine.post("check-in"), 200).json()["cancellation"] is None
    current = detail(staff, loan_id)
    capture = current if operation == "capture_jewellery" else current[operation]
    last_event = capture["history"][-1]
    if staff_reset:
        assert last_event["status"] == "station_reset_confirmed"
        assert last_event["operator_name"] == check(staff.get("auth/me"), 200).json()["name"]
        assert last_event["station_id"] is None
    else:
        assert last_event["status"] == ("station_reset" if acknowledged else "cancelled")
    replacement = check(staff.post(start), 200).json()["job"]
    assert replacement["job_id"] != job_id
    assert check(staff.post(cancel), 200).json()["reused"]
    if staff_reset:
        check(staff.post(confirm_idle, json={"confirmed": True}), 200)
        check(upload(machine, path, manifest, files), 410)
    assert check(machine.post("check-in"), 200).json()["job"] == replacement


def verify_report(staff, loan_id, station_pdf=None, *, tare_count=0, customer="Release Test One", packet="000123"):
    path = f"loans/{loan_id}/report.pdf"
    view = check(staff.get(path), 200)
    download = check(staff.get(path, params={"download": True}), 200)
    for response, mode in ((view, "inline"), (download, "attachment")):
        assert response.headers["content-type"] == "application/pdf"
        assert response.headers["content-disposition"] == f'{mode}; filename="EMBSYS-LOS-{loan_id}.pdf"'
        assert "no-store" in response.headers["cache-control"]
        assert "etag" not in response.headers and "last-modified" not in response.headers
        report = PdfReader(BytesIO(response.content))
        pages = [page.extract_text() for page in report.pages]
        assert customer in pages[0] and loan_id in pages[0]
        if station_pdf:
            station = [page.extract_text() for page in PdfReader(BytesIO(station_pdf)).pages]
            assert pages[-len(station):] == station
            summary = " ".join(pages[:-len(station)])
            assert "SYNTHETIC STATION REPORT" not in summary and "Station report updated after" not in summary
            if tare_count == 0:
                assert "Jewellery capture" in summary
                continue
            assert "Loan timing" in summary
            page_image_heights = []

            def measure_image(operator, operands, matrix, _text_matrix):
                if operator == b"Do" and objects[operands[0]].get("/Subtype") == "/Image":
                    heights.append(abs(matrix[3]))

            for page in report.pages[:-len(station)]:
                heights = []
                objects = page["/Resources"].get("/XObject", {})
                page.extract_text(visitor_operand_before=measure_image)
                page_image_heights.append(heights)
            assert sum(map(len, page_image_heights)) == 1 + tare_count
            assert max(page_image_heights[0]) >= 250, page_image_heights
            assert packet in summary and "70.410" in summary
            assert "Pledge captured" in summary and "Release captured" in summary
            if tare_count == 2:
                assert "13.125" in summary and "Loan closure" in summary
                assert "1 h 1 m 7 s" in summary
            else:
                assert "Pending release" in summary
        else:
            assert len(pages) == 1 and "Pending capture" in pages[0]


def pledge(staff, machine, loan_id, packet, *, with_pdf=False, occupied_packet=None):
    job = check(staff.post(f"loans/{loan_id}/capture-pledge-tare"), 200).json()["job"]
    assert job["operation"] == "pledge"
    assert check(machine.post("check-in"), 200).json()["job"] == job
    path = f"jobs/{job['job_id']}"
    job = check(machine.post(path + "/acknowledge"), 200).json()["job"]
    manifest, files = capture_payload(job, packet, "pledge")
    station_pdf = add_station_pdf(manifest, files, "pledge") if with_pdf else None
    if occupied_packet:
        conflict = check(machine.post(path + "/check-pledge-packet", json={"packet_id": occupied_packet}), 409).json()
        assert conflict["detail"]["code"] == "packet_in_use"
        rejected = dict(manifest, packet_id=occupied_packet, barcode=occupied_packet, printed_packet_number=occupied_packet)
        assert check(upload(machine, path, rejected, files), 409).json() == conflict
        current = detail(staff, loan_id)
        assert current["status"] == "draft" and current["pledge"]["result"] is None
        assert check(machine.post("check-in"), 200).json()["job"] == job
    assert check(machine.post(path + "/check-pledge-packet", json={"packet_id": packet}), 200).json() == {"available": True}
    check(upload(machine, path, dict(manifest, verification_result="MISMATCH"), files), 422)
    check(upload(machine, path, dict(manifest, printed_packet_number=packet + "0"), files), 422)
    check(upload(machine, path, dict(manifest, barcode=None, printed_packet_number=None), files), 422)
    check(upload(machine, path, dict(manifest, confirmed=False), files), 422)
    assert detail(staff, loan_id)["status"] == "draft"
    if occupied_packet:
        manifest.update(verification_result="OCR_ONLY", barcode="")
    completed = check(upload(machine, path, manifest, files), 200).json()
    assert completed["job"]["status"] == "completed" and not completed["duplicate"]
    assert check(upload(machine, path, manifest, files), 200).json() == dict(completed, duplicate=True)
    loan = detail(staff, loan_id)
    assert loan["status"] == "active" and loan["pledge"]["result"]["packet_id"] == packet
    assert loan["pledge"]["result"]["verification_result"] == manifest["verification_result"]
    timing = loan["tare_timing"]
    assert datetime.fromisoformat(timing["pledge_captured_at"]) == datetime.fromisoformat(manifest["captured_at"])
    assert timing["release_captured_at"] is None and timing["elapsed_seconds"] is None
    assert evidence(staff, loan["pledge"]["result"]["photo_url"]) == files["pledge_photo"][1]
    if with_pdf:
        assert evidence(staff, loan["pledge"]["result"]["station_pdf_url"]) == station_pdf
    return station_pdf


def race_pledges(staff, contenders, packet):
    uploads = []
    for machine, loan_id in contenders:
        job = check(staff.post(f"loans/{loan_id}/capture-pledge-tare"), 200).json()["job"]
        path = f"jobs/{job['job_id']}"
        check(machine.post(path + "/acknowledge"), 200)
        check(machine.post(path + "/check-pledge-packet", json={"packet_id": packet}), 200)
        uploads.append((machine, path, *capture_payload(job, packet, "pledge")))

    ready = Barrier(len(uploads), timeout=5)

    def submit(result):
        ready.wait()
        return upload(*result)

    with ThreadPoolExecutor(max_workers=len(uploads)) as concurrent:
        responses = list(concurrent.map(submit, uploads))
    assert sorted(response.status_code for response in responses) == [200, 409]
    winner = next(index for index, response in enumerate(responses) if response.status_code == 200)
    loser = 1 - winner
    assert responses[loser].json()["detail"]["code"] == "packet_in_use"
    assert detail(staff, contenders[winner][1])["status"] == "active"
    rejected = detail(staff, contenders[loser][1])
    assert rejected["status"] == "draft" and rejected["pledge"]["result"] is None
    machine, path, manifest, files = uploads[loser]
    # Packet numbers are strings. A number with fewer leading zeros is distinct.
    replacement = packet.lstrip("0")
    manifest.update(verification_result="QR_ONLY", packet_id=replacement, qr_code=replacement)
    manifest.pop("barcode")
    manifest.pop("printed_packet_number")
    check(upload(machine, path, manifest, files), 200)
    assert check(upload(machine, path, manifest, files), 200).json()["duplicate"]
    loan = detail(staff, contenders[loser][1])
    assert loan["status"] == "active" and loan["pledge"]["result"]["qr_code"] == replacement


def release(staff, machine, url, settings, loan_id, packet, *, wrong_first, reused_start=False, with_pdf=False,
            other_active_packet=None):
    base = f"loans/{loan_id}"
    start = base + "/capture-release-tare"
    close = base + "/close"
    confirmed = {"confirmed": True}
    check(staff.post(close, json=confirmed), 409)
    started = check(staff.post(start), 200).json()
    job = started["job"]
    job_id = job["job_id"]
    assert started["reused"] == reused_start and job["operation"] == "release"
    assert job["expected_packet_number"] == packet and job["station_id"] == settings["LOS_STATION_ID"]
    assert check(staff.post(start), 200).json() == dict(started, reused=True)
    assert check(machine.post("check-in"), 200).json()["job"] == job
    path = f"jobs/{job_id}"
    check(upload(machine, path, {}, {"photo": ("photo.png", b"x", "image/png")}), 409)
    job = check(machine.post(path + "/acknowledge"), 200).json()["job"]
    assert check(machine.post("check-in"), 200).json()["job"] == job
    manifest, files = capture_payload(job, packet, "release")
    station_pdf = add_station_pdf(manifest, files, "release") if with_pdf else None
    if other_active_packet:
        wrong = dict(manifest, packet_id=other_active_packet, barcode=other_active_packet,
                     printed_packet_number=other_active_packet)
        assert "original pledge" in check(upload(machine, path, wrong, files), 422).json()["detail"]
    if with_pdf:
        check(upload(machine, path, manifest, {"release_photo": files["release_photo"]}), 422)
        check(upload(machine, path, manifest, files | {"station_report": ("invalid.pdf", b"invalid", "application/pdf")}), 422)
        check(upload(machine, path, dict(manifest, station_pdf="release_photo"), files), 422)
    if wrong_first:
        wrong = packet.lstrip("0")
        bad_packet = dict(manifest, verification_result="BARCODE_ONLY", packet_id=wrong, barcode=wrong,
                          printed_packet_number=None)
        assert "original pledge" in check(upload(machine, path, bad_packet, files), 422).json()["detail"]
        check(upload(machine, path, dict(manifest, verification_result="OCR_ONLY"), files), 422)
        check(upload(machine, path, dict(manifest, confirmed=False), files), 422)
        check(upload(machine, path, dict(manifest, packet_id=int(packet)), files), 422)
        check(upload(machine, path, dict(manifest, barcode="000\x00124"), files), 422)
        check(upload(machine, path, {k: v for k, v in manifest.items() if k != "barcode"}, files), 422)
        check(upload(machine, path, manifest, {"wrong_photo": files["release_photo"]}), 422)
        rejected = detail(staff, loan_id)
        assert rejected["status"] == "active" and rejected["release"]["result"] is None
        assert check(staff.post(start), 200).json() == {"job": job, "reused": True}
        check(staff.post(close, json=confirmed), 409)
        with other_branch(settings) as (_, station_id, token, username, password):
            with httpx.Client(base_url=url + "/api/v1/") as outsider, station_client(url, station_id, token) as other:
                for action in (start, close):
                    check(outsider.post(action, json=confirmed), 401)
                check(outsider.get(base + "/report.pdf"), 401)
                check(outsider.post(base + f"/jobs/{job_id}/confirm-station-idle", json=confirmed), 401)
                check(outsider.get("loans", params={"status": "active", "q": packet}), 401)
                login(outsider, username, password, native=True)
                for action in (start, close):
                    check(outsider.post(action, json=confirmed), 404)
                check(outsider.get(base + "/report.pdf"), 404)
                check(outsider.post(base + f"/jobs/{job_id}/cancel"), 404)
                check(outsider.post(base + f"/jobs/{job_id}/confirm-station-idle", json=confirmed), 404)
                assert check(outsider.get("loans", params={"status": "active", "q": packet}), 200).json()["loans"] == []
                assert check(other.post("check-in"), 200).json()["job"] is None
                check(upload(other, path, manifest, files), 404)
                check(upload(outsider, "station/" + path, manifest, files), 401)
        manifest.update(verification_result="BARCODE_ONLY", printed_packet_number=None)
    result = check(upload(machine, path, manifest, files), 200).json()
    assert not result["duplicate"] and result["job"]["status"] == "completed"
    check(staff.post(base + f"/jobs/{job_id}/cancel"), 409)
    assert check(upload(machine, path, manifest, files), 200).json() == dict(result, duplicate=True)
    check(upload(machine, path, dict(manifest, weight_g=1), files), 409)
    if with_pdf:
        changed_files = files.copy()
        add_station_pdf(manifest.copy(), changed_files, "pledge")
        check(upload(machine, path, manifest, changed_files), 409)
    accepted = detail(staff, loan_id)
    assert accepted["status"] == "active" and accepted["closure"] is None
    stored = accepted["release"]["result"]
    for key in ("confirmed", "verification_result", "weight_g", "packet_id", "barcode", "printed_packet_number"):
        assert stored[key] == manifest[key]
    assert datetime.fromisoformat(stored["captured_at"]) == datetime.fromisoformat(manifest["captured_at"])
    check(staff.post(close), 422)
    check(staff.post(close, json={"confirmed": False}), 422)
    check(staff.post(close, json={"confirmed": "true"}), 422)
    with ThreadPoolExecutor(max_workers=2) as concurrent:
        responses = list(concurrent.map(lambda _: check(staff.post(close, json=confirmed), 200).json(), range(2)))
    assert sorted(response["reused"] for response in responses) == [False, True]
    assert responses[0]["closure"] == responses[1]["closure"]
    closed = detail(staff, loan_id)
    assert closed["status"] == "closed" and closed["closure"] == responses[0]["closure"]
    assert closed["closure"]["closed_by"] == check(staff.get("auth/me"), 200).json()["id"]
    assert closed["pledge"] == accepted["pledge"] and closed["release"] == accepted["release"]
    assert evidence(staff, stored["photo_url"]) == files["release_photo"][1]
    if with_pdf:
        assert evidence(staff, stored["station_pdf_url"]) == station_pdf
    evidence(staff, closed["pledge"]["result"]["photo_url"])
    evidence(staff, closed["result"]["station_pdf_url"])
    assert check(staff.get("loans", params={"status": "active", "q": packet}), 200).json()["loans"] == []
    assert check(staff.post(start), 200).json() == {"job": result["job"], "reused": True}
    assert check(upload(machine, path, manifest, files), 200).json() == dict(result, duplicate=True)
    assert check(machine.post("check-in"), 200).json()["job"] is None
    with psycopg.connect(settings["LOS_DATABASE_URL"]) as db:
        assert db.execute("SELECT count(*) FROM release_results WHERE job_id = %s", (job_id,)).fetchone() == (1,)
        expected_media = [("release_photo",), ("station_pdf",)] if with_pdf else [("release_photo",)]
        assert db.execute("SELECT kind FROM private_media WHERE job_id = %s ORDER BY kind", (job_id,)).fetchall() == expected_media
        assert db.execute("SELECT status FROM job_events WHERE job_id = %s ORDER BY id", (job_id,)).fetchall() == [
            ("queued",), ("acknowledged",), ("completed",),
        ]
    print(f"Verified {'wrong-packet retry and access controls' if wrong_first else 'successful release'}, closure and replay for {loan_id}.", flush=True)
    return station_pdf


def main():
    with test_database(read_env()) as settings:
        for args in (("alembic", "upgrade", "0002"), ("alembic", "upgrade", "head"), ("los.seed",)):
            command, options = backend(settings, *args)
            subprocess.run(command, **options, check=True)
        with server(settings) as url, httpx.Client(base_url=url + "/api/v1/") as staff, station_client(
            url, settings["LOS_STATION_ID"], settings["LOS_STATION_TOKEN"],
        ) as machine:
            login(staff, settings["LOS_STAFF_USERNAME"], settings["LOS_STAFF_PASSWORD"])
            first = draft(staff, settings, "Release Test One")
            verify_report(staff, first)
            check(staff.post(f"loans/{first}/capture-release-tare"), 409)
            check(staff.post(f"loans/{first}/capture-pledge-tare"), 409)
            exercise(staff, url, settings, first)
            original_url = detail(staff, first)["result"]["station_pdf_url"]
            original = evidence(staff, original_url)
            verify_report(staff, first, original)
            second = draft(staff, settings, "Release Test Two")
            blocker = draft(staff, settings, "Release Test Busy Station")
            cancel_capture(staff, machine, second, blocker, "capture_jewellery", acknowledged=False)
            cancel_capture(staff, machine, second, blocker, "capture_jewellery", acknowledged=True)
            page = check(staff.get("loans", params={"q": second, "limit": 1}), 200).json()
            row, = page["loans"]
            assert (row["loan_id"], row["status"], row["job_status"]) == (second, "draft", "queued")
            assert page["next_before"] is None
            assert poll(machine)["status"] == "completed"
            jewellery = detail(staff, second)
            assert [event["status"] for event in jewellery["history"]] == [
                "queued", "cancelled", "queued", "acknowledged", "cancelled", "station_reset",
                "queued", "acknowledged", "completed",
            ]
            completed_job = jewellery["job"]["job_id"]
            check(staff.post(f"loans/{second}/jobs/{completed_job}/cancel"), 409)
            assert detail(staff, second) == jewellery
            print("Verified queued jewellery cancellation, in-progress revocation and recapture.", flush=True)
            cancel_capture(staff, machine, first, second, "pledge", acknowledged=False)
            cancel_capture(staff, machine, first, second, "pledge", acknowledged=True)
            pledge_pdf = pledge(staff, machine, first, "000123", with_pdf=True)
            pledge(staff, machine, second, "000124", occupied_packet="000123")
            verify_report(staff, first, pledge_pdf, tare_count=1)
            print("Pledge regressions passed, including mismatch rejection, activation, retained photo and upload replay.", flush=True)
            for query, loan_id, packet in (("000123", first, "000123"), (first, first, "000123"), (second, second, "000124")):
                matches = check(staff.get("loans", params={"q": query, "status": "active"}), 200).json()["loans"]
                assert [(row["loan_id"], row["status"], row["job_status"], row["pledge_packet_number"]) for row in matches] == [
                    (loan_id, "active", "completed", packet),
                ]
            assert check(staff.get("loans", params={"q": "123", "status": "active"}), 200).json()["loans"] == []
            check(staff.post(f"loans/{blocker}/capture-jewellery"), 200)
            assert str(blocker) in check(staff.post(f"loans/{first}/capture-release-tare"), 409).json()["detail"]
            assert detail(staff, first)["release"] is None
            assert poll(machine)["status"] == "completed"
            print("Busy station rejected release without creating a job.", flush=True)
            cancel_capture(staff, machine, first, second, "release", acknowledged=True, staff_reset=True)
            print("Verified queued cancellation, pledge revocation with station reset, and release revocation with staff-confirmed idle.", flush=True)
            with psycopg.connect(settings["LOS_DATABASE_URL"]) as db:
                db.execute("INSERT INTO stations (id, branch_code, name, credential_hash) VALUES (%s, %s, %s, %s)", (
                    "000-ALTERNATE", settings["LOS_BRANCH_CODE"], "Alternate station", digest("unused"),
                ))
            release_pdf = release(staff, machine, url, settings, first, "000123", wrong_first=False,
                                  reused_start=True, with_pdf=True, other_active_packet="000124")
            release(staff, machine, url, settings, second, "000124", wrong_first=True)
            with station_client(url, "000-ALTERNATE", "unused") as alternate:
                contenders = []
                for client, station_id in ((machine, settings["LOS_STATION_ID"]), (alternate, "000-ALTERNATE")):
                    loan_id = draft(staff, settings, f"Packet Claim Test {len(contenders) + 1}")
                    check(staff.post(f"loans/{loan_id}/capture-jewellery", json={"station_id": station_id}), 200)
                    assert poll(client)["status"] == "completed"
                    contenders.append((client, loan_id))
                race_pledges(staff, contenders, "000123")
            print("Verified packet reuse after closure and one winner when two stations pledge it concurrently.", flush=True)
            verify_report(staff, first, release_pdf, tare_count=2)
            assert evidence(staff, original_url) == original
            legacy_pdf = evidence(staff, detail(staff, second)["result"]["station_pdf_url"])
            verify_report(staff, second, legacy_pdf, tare_count=2, customer="Release Test Two", packet="000124")
            timing = detail(staff, first)["tare_timing"]
            assert datetime.fromisoformat(timing["pledge_captured_at"]) == datetime.fromisoformat("2026-12-04T08:01:02Z")
            assert datetime.fromisoformat(timing["release_captured_at"]) == datetime.fromisoformat("2026-12-04T09:02:09Z")
            assert timing["elapsed_seconds"] == 3667
            print("Verified saved capture timing, appended station pages and the separate original PDF.", flush=True)
        with server(settings) as url, httpx.Client(base_url=url + "/api/v1/") as staff:
            login(staff, settings["LOS_STAFF_USERNAME"], settings["LOS_STAFF_PASSWORD"], native=True)
            verify_report(staff, first, release_pdf, tare_count=2)
            for loan_id in (first, second):
                closed = detail(staff, loan_id)
                assert closed["status"] == "closed" and closed["closure"]["closed_at"]
                evidence(staff, closed["release"]["result"]["photo_url"])
            result_for(staff, blocker)
            print("Closure records, release evidence and the jewellery-only draft survived an API restart.", flush=True)


if __name__ == "__main__":
    main()
