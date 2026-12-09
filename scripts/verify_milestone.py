#!/usr/bin/env python3
"""Verify assignment isolation, upload idempotency, evidence access and restart persistence."""
import argparse
import json
import secrets
import sys
from contextlib import contextmanager
from pathlib import Path

import httpx
import psycopg

from station_sim import read_env, payload, poll, station_client

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from los.auth import digest, password_hash


def check(response, status):
    if response.status_code != status:
        raise AssertionError(f"{response.request.method} {response.request.url.path}: "
                             f"expected {status}, got {response.status_code}: {response.text[:500]}")
    return response


@contextmanager
def other_branch(settings):
    suffix = secrets.token_hex(5)
    branch = f"TEST-{suffix}"
    station_id = f"TEST-{suffix}"
    token = secrets.token_urlsafe(32)
    username = f"test-{suffix}"
    password = secrets.token_urlsafe(24)
    with psycopg.connect(settings["LOS_DATABASE_URL"]) as db:
        db.execute("INSERT INTO branches VALUES (%s,'Temporary verification branch','Asia/Kolkata')", (branch,))
        db.execute("INSERT INTO stations (id,branch_code,name,credential_hash) VALUES (%s,%s,'Verification station',%s)",
                   (station_id, branch, digest(token)))
        staff_id = db.execute("INSERT INTO staff (username,name,password_hash) VALUES (%s,'Verification operator',%s) RETURNING id",
                              (username, password_hash(password))).fetchone()[0]
        db.execute("INSERT INTO staff_branches VALUES (%s,%s)", (staff_id, branch))
    try:
        yield branch, station_id, token, username, password
    finally:
        with psycopg.connect(settings["LOS_DATABASE_URL"]) as db:
            db.execute("DELETE FROM stations WHERE id = %s", (station_id,))
            db.execute("DELETE FROM staff WHERE id = %s", (staff_id,))
            db.execute("DELETE FROM branches WHERE code = %s", (branch,))


def login(client, username, password, *, native=False):
    result = check(client.post("auth/login", json={
        "username": username, "password": password, "client": "native" if native else "web",
    }), 200).json()
    if native:
        client.headers["Authorization"] = f"Bearer {result['access_token']}"


def result_for(client, loan_id):
    loan = check(client.get(f"loans/{loan_id}"), 200).json()
    assert loan["status"] == "draft"
    assert loan["job"]["status"] == "completed"
    assert [event["status"] for event in loan["history"]] == ["queued", "acknowledged", "completed"]
    assert loan["history"][0]["operator_name"]
    result = loan["result"]
    assert result["synthetic"] and len(result["items"]) == loan["declared_piece_count"] and result["group_photos"]
    paths = [item["photo_url"] for item in result["items"]] + [group["photo_url"] for group in result["group_photos"]]
    for path in paths:
        assert check(client.get(path.removeprefix('/api/v1/')), 200).headers["content-type"] == "image/png"
    pdf = check(client.get(result["station_pdf_url"].removeprefix("/api/v1/")), 200)
    assert pdf.headers["content-type"] == "application/pdf"
    assert pdf.content.startswith(b"%PDF-")
    return loan


def exercise(staff, url, settings, loan_id):
    with station_client(url, settings["LOS_STATION_ID"], settings["LOS_STATION_TOKEN"]) as machine:
        assignment = check(staff.post(f"loans/{loan_id}/capture-jewellery"), 200).json()
        job = assignment["job"]
        assert job["los_loan_id"] == loan_id
        assert len(job["loan_id"]) == 8 and job["loan_id"].isdigit()
        job_id = assignment["job"]["job_id"]
        assert assignment["job"]["status"] == "queued"
        repeated = check(staff.post(f"loans/{loan_id}/capture-jewellery"), 200).json()
        assert repeated["reused"] and repeated["job"]["job_id"] == job_id
        second = check(staff.post("loans", data={
            "branch_code": settings["LOS_BRANCH_CODE"], "customer_name": "Demo Customer Cedar",
            "declared_piece_count": "1",
        }), 201).json()
        check(staff.post(f"loans/{second['loan_id']}/capture-jewellery"), 409)
        check(staff.post("loans", data={
            "branch_code": settings["LOS_BRANCH_CODE"], "customer_name": "Demo Invalid Count",
            "declared_piece_count": "1000",
        }), 422)
        print("Repeat start reused the job, busy station rejected another draft, and count 1000 was rejected.", flush=True)
        first_checkin = check(machine.post("check-in"), 200).json()
        assert first_checkin["job"]["job_id"] == job_id
        path = f"jobs/{job_id}"
        acknowledged = check(machine.post(f"{path}/acknowledge"), 200).json()["job"]
        resumed = check(machine.post("check-in"), 200).json()["job"]
        assert resumed == acknowledged and resumed["status"] == "acknowledged"
        manifest, files = payload(acknowledged)
        body = {"manifest": json.dumps(manifest)}

        def upload(client, upload_body=body, upload_files=files):
            return client.post(f"{path}/result", data=upload_body, files=upload_files)

        missing = dict(manifest, group_photos=[])
        check(upload(machine, {"manifest": json.dumps(missing)}, {k: v for k, v in files.items() if k != "group"}), 422)
        invalid_files = dict(files, group=("group.png", b"not a photo", "image/png"))
        check(upload(machine, upload_files=invalid_files), 422)
        print("The acknowledged assignment resumed, and missing or invalid group images were rejected.", flush=True)

        with other_branch(settings) as (branch, other_id, other_token, other_username, other_password):
            with station_client(url, other_id, other_token) as other:
                assert check(other.post("check-in"), 200).json()["job"] is None
                check(other.post(f"{path}/acknowledge"), 404)
                check(upload(other), 404)
            with station_client(url, settings["LOS_STATION_ID"], other_token) as invalid:
                check(invalid.post("check-in"), 401)

            completed = poll(machine)
            assert completed["status"] == "completed"
            duplicate = check(upload(machine), 200).json()
            assert duplicate["duplicate"] and duplicate["job"]["job_id"] == job_id
            modified = dict(manifest, synthetic=False)
            check(upload(machine, {"manifest": json.dumps(modified)}), 409)
            detail = result_for(staff, loan_id)
            evidence = detail["result"]["items"][0]["photo_url"].removeprefix("/api/v1/")

            with httpx.Client(base_url=url + "/api/v1/") as outsider:
                check(outsider.get(evidence), 401)
                login(outsider, other_username, other_password, native=True)
                assert check(outsider.get("loans"), 200).json()["loans"] == []
                assert check(outsider.get("branches"), 200).json()[0]["code"] == branch
                check(outsider.get(f"loans/{loan_id}"), 404)
                check(outsider.get(evidence), 404)

        with psycopg.connect(settings["LOS_DATABASE_URL"]) as db:
            assert db.execute("SELECT count(*) FROM jewellery_results WHERE job_id = %s", (job_id,)).fetchone()[0] == 1
            assert db.execute("SELECT count(*) FROM private_media WHERE job_id = %s", (job_id,)).fetchone()[0] == len(files)
        assert check(machine.post("check-in"), 200).json()["job"] is None
        print("Wrong station and cross-branch staff were blocked. Replay produced one result and one set of files.", flush=True)
        print(f"Verified draft {loan_id}, its audit transitions, images and PDF.", flush=True)


def main():
    settings = read_env()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:" + settings.get("LOS_PORT", "8080"))
    parser.add_argument("--loan-id", required=True, help="Unassigned browser-created draft, or completed draft for --after-restart.")
    parser.add_argument("--after-restart", action="store_true")
    options = parser.parse_args()
    url = options.url.rstrip("/")
    with httpx.Client(base_url=url + "/api/v1/", timeout=25) as staff:
        login(staff, settings["LOS_STAFF_USERNAME"], settings["LOS_STAFF_PASSWORD"])
        if options.after_restart:
            result_for(staff, options.loan_id)
            assert any(row["loan_id"] == options.loan_id for row in
                       check(staff.get("loans", params={"q": options.loan_id}), 200).json()["loans"])
            print(f"Loan {options.loan_id}, audit history and evidence survived restart.")
        else:
            exercise(staff, url, settings, options.loan_id)


if __name__ == "__main__":
    main()
