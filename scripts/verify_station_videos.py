#!/usr/bin/env python3
"""Exercise delayed station video uploads on an isolated PostgreSQL database."""
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO

import av
import httpx
import psycopg
from pypdf import PdfReader
from psycopg.types.json import Jsonb
from reportlab.pdfgen import canvas

from station_sim import payload, read_env, station_client
from verify_milestone import check, login, other_branch
from verify_release import backend, detail, evidence, pledge, release, server, test_database, upload


def recording(format, *, codec=None, shades=(90, 140)):
    buffer = BytesIO()
    with av.open(buffer, "w", format=format) as output:
        stream = output.add_stream(codec or ("av1" if format == "webm" else "mjpeg"), rate=5)
        stream.width = stream.height = 64
        stream.pix_fmt = "yuv420p" if format == "webm" else "yuvj420p"
        for shade in shades:
            frame = av.VideoFrame(64, 64, stream.pix_fmt)
            for plane in frame.planes:
                plane.update(bytes([shade]) * plane.buffer_size)
            for packet in stream.encode(frame):
                output.mux(packet)
        for packet in stream.encode():
            output.mux(packet)
    return buffer.getvalue()


def video_entry(photo, format="webm"):
    return {"capture_id": "capture-" + photo, "photo": photo, "video": photo + "_video", "format": format}


def ref(job, photo):
    return {"job_id": job, "video": photo + "_video"}


def update(url, job, revision, stage, entries, refs, recordings, label):
    output = BytesIO()
    pdf = canvas.Canvas(output, invariant=True)
    pdf.drawString(45, 800, label)
    for index, entry in enumerate(refs):
        target = f"{url}/reports/station-jobs/{entry['job_id']}/videos/{entry['video']}"
        y = 775 - 20 * index
        pdf.drawString(45, y, "Watch loan capture video" if entry["video"] == "loan_video" else entry["video"])
        pdf.linkURL(target, (45, y - 2, 240, y + 12))
    pdf.save()
    manifest = {"job_id": job, "report_revision": revision, "report_stage": stage,
                "station_pdf": "station_report", "videos": entries, "report_video_refs": refs}
    files = {entry["video"]: (entry["video"] + "." + entry["format"], recordings[entry["format"]],
                              "video/webm" if entry["format"] == "webm" else "video/x-msvideo")
             for entry in entries}
    files["station_report"] = ("station_report.pdf", output.getvalue(), "application/pdf")
    return manifest, files


def deliver(machine, submission):
    manifest, files = submission
    return machine.post(f"jobs/{manifest['job_id']}/video-result", data={"manifest": json.dumps(manifest)}, files=files)


def accepted(machine, submission):
    manifest, _ = submission
    assert check(deliver(machine, submission), 200).json() == {
        "job_id": manifest["job_id"], "accepted": True, "report_revision": manifest["report_revision"]}


def assert_report(staff, loan_id, expected, label, stage, refs):
    report = detail(staff, loan_id)["station_report"]
    assert report["report_stage"] == stage
    assert {(ref["job_id"], ref["video"]) for ref in report["report_video_refs"]} == {(ref["job_id"], ref["video"]) for ref in refs}
    assert evidence(staff, report["station_pdf_url"]) == expected
    merged = PdfReader(BytesIO(check(staff.get(f"loans/{loan_id}/report.pdf"), 200).content))
    assert label in merged.pages[-1].extract_text()
    links = []
    for page in merged.pages:
        for annotation in page.get("/Annots", []):
            action = annotation.get_object().get("/A")
            if action and action.get("/S") == "/URI":
                links.append(str(action["/URI"]))
    return links


def exercise(settings, url, staff, machine, recordings):
    loan_id = check(staff.post("loans", data={"branch_code": settings["LOS_BRANCH_CODE"],
                    "customer_name": "Release Test One", "declared_piece_count": "2"}), 201).json()["loan_id"]
    jewellery = check(staff.post(f"loans/{loan_id}/capture-jewellery"), 200).json()["job"]
    job = jewellery["job_id"]
    item1 = ref(job, "item_1")
    early = update(url, job, 2, "jewellery", [video_entry("item_1")], [item1], recordings, "First video report")
    check(deliver(machine, early), 409)
    jewellery = check(machine.post(f"jobs/{job}/acknowledge"), 200).json()["job"]
    manifest, files = payload(jewellery)
    manifest["group_photos"][0]["photo"] = "group_1"
    files["group_1"] = files.pop("group")
    manifest["group_photos"].append(dict(manifest["group_photos"][0], photo="group_2"))
    files["group_2"] = files["group_1"]
    check(upload(machine, f"jobs/{job}", manifest, files), 200)
    original = detail(staff, loan_id)
    assert original["job"]["status"] == "completed" and "video" not in original["result"]["items"][0]
    assert original["station_report"]["report_revision"] == 1
    # Simulate a pre-video database containing completed evidence and the old manifest layout.
    command, options = backend(settings, "alembic", "downgrade", "0011")
    subprocess.run(command, **options, check=True)
    with psycopg.connect(settings["LOS_DATABASE_URL"]) as db:
        legacy_result = original["result"]
        for capture in legacy_result["items"] + legacy_result["group_photos"]:
            capture.pop("photo_field")
        db.execute("UPDATE jewellery_results SET manifest = %s WHERE job_id = %s", (Jsonb(legacy_result), job))
    command, options = backend(settings, "alembic", "upgrade", "head")
    subprocess.run(command, **options, check=True)
    migrated = detail(staff, loan_id)
    assert migrated["result"] == legacy_result
    assert migrated["station_report"]["station_pdf_url"] == original["station_report"]["station_pdf_url"]
    assert migrated["station_report"]["report_revision"] == 1
    assert check(upload(machine, f"jobs/{job}", manifest, files), 200).json()["duplicate"]
    original = migrated
    # A loan can become active and even close before all recordings are delivered.
    pledge(staff, machine, loan_id, "VIDEO-123", with_pdf=True)
    pledge_job = detail(staff, loan_id)["pledge"]["job"]["job_id"]
    assert detail(staff, loan_id)["status"] == "active"
    release(staff, machine, url, settings, loan_id, "VIDEO-123", wrong_first=False, with_pdf=True)
    closed = detail(staff, loan_id)
    release_job = closed["release"]["job"]["job_id"]
    assert closed["status"] == "closed"
    assert closed["station_report"]["report_stage"] == "release"
    release_pdf = evidence(staff, closed["station_report"]["station_pdf_url"])
    # Old jewellery PDF arrives after closure: keep the release report, but expose the clip.
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: accepted(machine, early), range(2)))
    assert detail(staff, loan_id)["station_report"] == closed["station_report"]
    assert evidence(staff, closed["station_report"]["station_pdf_url"]) == release_pdf
    conflicting = update(url, job, 2, "jewellery", [video_entry("item_1")], [item1], recordings, "Conflicting PDF")
    check(deliver(machine, conflicting), 409)
    item2, group1, group2 = (ref(job, photo) for photo in ("item_2", "group_1", "group_2"))
    entries = [video_entry("item_2"), video_entry("group_1", "avi"), video_entry("group_2")]
    batch = update(url, job, 3, "release", entries, [item1, item2, group1, group2], recordings, "Jewellery batch")
    batch_manifest, batch_files = batch
    check(deliver(machine, (batch_manifest, {k: v for k, v in batch_files.items() if k != "group_2_video"})), 422)
    check(deliver(machine, (batch_manifest, batch_files | {"group_2_video": ("bad.webm", b"invalid", "video/webm")})), 422)
    check(deliver(machine, (batch_manifest, batch_files | {"item_2_video": ("large.webm", b"x" * 200_000, "video/webm")})), 413)
    check(deliver(machine, (batch_manifest, batch_files | {"group_1_video": ("large.avi", b"x" * 500_000, "video/x-msvideo")})), 413)
    check(deliver(machine, (batch_manifest, batch_files | {"item_2_video": ("vp8.webm", recordings["vp8"], "video/webm")})), 422)
    check(deliver(machine, (batch_manifest, batch_files | {"item_2_video": ("truncated.webm", recordings["webm"][:-20], "video/webm")})), 422)
    check(deliver(machine, (dict(batch_manifest, videos=[dict(entries[0], photo="item_999"), *entries[1:]]), batch_files)), 422)
    check(deliver(machine, (dict(batch_manifest, report_video_refs=[*batch_manifest["report_video_refs"], ref(pledge_job, "pledge_photo")]), batch_files)), 422)
    # A conflict after a new clip was inserted must roll back the entire transaction.
    conflict_batch = update(url, job, 3, "release", [entries[0], dict(video_entry("item_1"), capture_id="different")],
                            [item1, item2], recordings, "Rollback")
    check(deliver(machine, conflict_batch), 409)
    assert "video" not in detail(staff, loan_id)["result"]["items"][1]
    # Legacy stations sometimes omit the format field for AVI.
    legacy_batch = dict(batch_manifest, videos=[{k: v for k, v in entry.items() if k != "format" or entry["format"] != "avi"}
                                               for entry in batch_manifest["videos"]])
    accepted(machine, (legacy_batch, batch_files))
    accepted(machine, batch)
    accepted(machine, early)  # acknowledged revision retry after a later revision
    links = assert_report(staff, loan_id, batch_files["station_report"][1], "Jewellery batch", "release", [item1,item2,group1,group2])
    assert len(links) == 4
    pledge_ref, release_ref = ref(pledge_job, "pledge_photo"), ref(release_job, "release_photo")
    # A delayed pledge stage PDF must not displace the full release-stage PDF.
    pledge_update = update(url, pledge_job, 2, "pledge", [video_entry("pledge_photo")], [item1, pledge_ref], recordings, "Late pledge")
    accepted(machine, pledge_update)
    assert detail(staff, loan_id)["station_report"]["job_id"] == job
    coverage = [item1, item2, group1, group2, pledge_ref, release_ref]
    final = update(url, release_job, 2, "release", [video_entry("release_photo")], coverage, recordings, "Complete release report")
    accepted(machine, final)
    accepted(machine, pledge_update)
    final_pdf = final[1]["station_report"][1]
    links = assert_report(staff, loan_id, final_pdf, "Complete release report", "release", coverage)
    assert len(links) == 6
    for item in coverage:
        assert f"{url}/reports/station-jobs/{item['job_id']}/videos/{item['video']}" in links
    # A higher revision from another job with less coverage cannot supplant this report.
    incomplete_update = update(url, job, 5, "release", [video_entry("item_1")], [item1], recordings, "Less complete")
    accepted(machine, incomplete_update)
    skipped = update(url, job, 4, "release", [video_entry("item_1")], [item1], recordings, "Out of order")
    check(deliver(machine, skipped), 409)
    assert detail(staff, loan_id)["station_report"]["job_id"] == release_job
    current = detail(staff, loan_id)
    captures = [*current["result"]["items"], *current["result"]["group_photos"], current["pledge"]["result"], current["release"]["result"]]
    assert len(captures) == 6 and all("video" in c for c in captures)
    for capture in captures:
        video = capture["video"]
        assert video["size_bytes"] == len(recordings[video["format"]])
        assert check(staff.get(url + video["download_url"]), 200).content == recordings[video["format"]]
        assert check(staff.get(url + video["url"]), 200).headers["content-type"].startswith("text/html")
        response = check(staff.get(url + video["media_url"], headers={"Range": "bytes=0-9"}), 206)
        assert response.content == recordings[video["format"]][:10]
        assert "no-store" in response.headers["cache-control"]
    for saved, actual in zip(original["result"]["items"] + original["result"]["group_photos"], captures):
        assert {k: v for k, v in actual.items() if k != "video"} == saved
        assert evidence(staff, actual["photo_url"]) == evidence(staff, saved["photo_url"])
    assert evidence(staff, original["result"]["station_pdf_url"]) == evidence(staff, current["result"]["station_pdf_url"])
    with other_branch(settings) as (_, other_id, token, user, password):
        with station_client(url, other_id, token) as other, httpx.Client(base_url=url + "/api/v1/") as outsider:
            check(deliver(other, final), 404)
            check(outsider.get(url + captures[0]["video"]["url"]), 401)
            login(outsider, user, password)
            check(outsider.get(url + captures[0]["video"]["url"]), 404)
            check(outsider.get(url + captures[0]["video"]["download_url"]), 404)
            check(outsider.get(url + current["station_report"]["station_pdf_url"]), 404)
    with psycopg.connect(settings["LOS_DATABASE_URL"]) as db:
        assert db.execute("SELECT count(*), count(DISTINCT loan_id) FROM station_videos").fetchone() == (6, 1)
        assert db.execute("SELECT count(*) FROM station_report_revisions").fetchone() == (8,)
        assert db.execute("SELECT count(*) FROM private_media WHERE kind = 'station_video'").fetchone() == (6,)
    return loan_id, final_pdf


def cumulative_update(url, job, revision, stage, capture_ids, video, label):
    entry = {"video": "loan_video", "format": "webm", "scope": "loan", "capture_ids": capture_ids}
    refs = [{"job_id": job, "video": "loan_video"}]
    manifest, files = update(url, job, revision, stage, [entry], refs, {"webm": video}, label)
    return dict(manifest, video_scope="loan"), files


def assert_current_report(staff, loan_id, url, expected_job, captures, stage, title):
    loan = detail(staff, loan_id)
    video = loan["loan_video"]
    assert video["job_id"] == expected_job and video["capture_ids"] == captures
    assert loan["station_report"]["report_stage"] == stage
    response = check(staff.get(f"loans/{loan_id}/report.pdf"), 200)
    assert "no-store" in response.headers["cache-control"]
    report = PdfReader(BytesIO(response.content))
    station_pdf = PdfReader(BytesIO(evidence(staff, loan["station_report"]["station_pdf_url"])))
    station_text = [page.extract_text() for page in station_pdf.pages]
    assert [page.extract_text() for page in report.pages[1:]] == station_text
    assert title in station_text[-1]
    assert "Watch loan capture video" in report.pages[0].extract_text()

    def links(page):
        return [str(action["/URI"]) for annotation in page.get("/Annots", [])
                if (action := annotation.get_object().get("/A")) and action.get("/S") == "/URI"]

    target = url + video["url"]
    assert links(report.pages[0]) == [target]
    for original_page, copied_page in zip(station_pdf.pages, report.pages[1:]):
        assert links(copied_page) == [target for link in links(original_page) if link.endswith("/videos/loan_video")]
    return loan


def exercise_cumulative(settings, url, staff, machine, recordings):
    loan_id = check(staff.post("loans", data={"branch_code": settings["LOS_BRANCH_CODE"],
                    "customer_name": "Cumulative Video Test", "declared_piece_count": "1"}), 201).json()["loan_id"]
    job = check(staff.post(f"loans/{loan_id}/capture-jewellery"), 200).json()["job"]["job_id"]
    captures = ["retained-attempt", "jewel", "group"]
    jewelled = cumulative_update(url, job, 2, "jewellery", captures, recordings["webm"], "Jewellery with video")
    check(deliver(machine, jewelled), 409)
    assigned = check(machine.post(f"jobs/{job}/acknowledge"), 200).json()["job"]
    manifest, files = payload(assigned)
    check(upload(machine, f"jobs/{job}", manifest, files), 200)
    original = detail(staff, loan_id)
    assert original["job"]["status"] == "completed" and original["loan_video"] is None
    manifest, files = jewelled
    for name, file, status in (
        ("loan_video", ("loan_video.webm", recordings["vp8"], "video/webm"), 422),
        ("loan_video", ("loan_video.webm", recordings["webm"], "application/octet-stream"), 422),
        ("loan_video", ("another.webm", recordings["webm"], "video/webm"), 422),
        ("loan_video", ("loan_video.webm", b"x" * 200_000, "video/webm"), 413),
        ("loan_video", ("loan_video.webm", recordings["webm"][:-20], "video/webm"), 422),
        ("station_report", ("station_report.pdf", b"%PDF-invalid\n%%EOF", "application/pdf"), 422),
        ("station_report", ("station_report.pdf", b"x" * (32 * 1024 * 1024 + 1), "application/pdf"), 413),
    ):
        check(deliver(machine, (manifest, files | {name: file})), status)
    check(deliver(machine, (dict(manifest, report_stage="release"), files)), 409)
    check(deliver(machine, (dict(manifest, videos=[dict(manifest["videos"][0], capture_ids=["jewel", "jewel"])]), files)), 422)
    assert detail(staff, loan_id)["loan_video"] is None
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: accepted(machine, jewelled), range(2)))
    current = assert_current_report(staff, loan_id, url, job, captures, "jewellery", "Jewellery with video")
    assert current["result"] == original["result"]
    assert evidence(staff, current["station_report"]["station_pdf_url"]) == files["station_report"][1]
    conflicting_capture_ids = dict(manifest, videos=[dict(manifest["videos"][0], capture_ids=captures[::-1])])
    check(deliver(machine, (conflicting_capture_ids, files)), 409)
    check(deliver(machine, (manifest, files | {"loan_video": ("loan_video.webm", recordings["release"], "video/webm")})), 409)

    pledge(staff, machine, loan_id, "CUMULATIVE-123", with_pdf=True)
    current = assert_current_report(staff, loan_id, url, job, captures, "pledge", "updated after pledge tare")
    pledge_job = current["pledge"]["job"]["job_id"]
    pledge_ids = captures + ["tare_pledge"]
    pledged = cumulative_update(url, pledge_job, 2, "pledge", pledge_ids, recordings["webm"], "Pledge with video")
    accepted(machine, pledged)
    assert_current_report(staff, loan_id, url, pledge_job, pledge_ids, "pledge", "Pledge with video")

    release(staff, machine, url, settings, loan_id, "CUMULATIVE-123", wrong_first=False, with_pdf=True)
    current = assert_current_report(staff, loan_id, url, pledge_job, pledge_ids, "release", "updated after release tare")
    assert current["status"] == "closed"
    release_job = current["release"]["job"]["job_id"]
    release_ids = pledge_ids + ["tare_release"]
    released = cumulative_update(url, release_job, 3, "release", release_ids, recordings["release"], "Release with video")
    accepted(machine, released)
    delayed = (
        cumulative_update(url, job, 20, "jewellery", captures + ["late-jewel"], recordings["webm"], "Late jewellery"),
        cumulative_update(url, release_job, 2, "release", release_ids[1:], recordings["webm"], "Late release revision"),
        cumulative_update(url, pledge_job, 3, "release", release_ids[1:], recordings["webm"], "Late partial merge"),
        pledged,
        jewelled,
    )
    for submission in delayed:
        accepted(machine, submission)
        assert_current_report(staff, loan_id, url, release_job, release_ids, "release", "Release with video")
    current = detail(staff, loan_id)
    assert current["loan_video"]["report_revision"] == 3
    assert evidence(staff, current["station_report"]["station_pdf_url"]) == released[1]["station_report"][1]
    for capture_job, clip in ((job, recordings["webm"]), (pledge_job, recordings["webm"]), (release_job, recordings["release"])):
        link = url + f"/reports/station-jobs/{capture_job}/videos/loan_video"
        assert "<video controls" in check(staff.get(link), 200).text
        download = check(staff.get(link + "?download=true"), 200)
        assert download.content == clip and download.headers["content-type"] == "video/webm"
        assert 'attachment; filename="loan_video.webm"' == download.headers["content-disposition"]
        assert check(staff.get(link + "?media=true", headers={"Range": "bytes=0-9"}), 206).content == clip[:10]
    with other_branch(settings) as (_, other_id, token, user, password):
        with station_client(url, other_id, token) as other, httpx.Client(base_url=url + "/api/v1/") as outsider:
            check(deliver(other, released), 404)
            for path in ("url", "download_url", "media_url"):
                check(outsider.get(url + current["loan_video"][path]), 401)
            login(outsider, user, password)
            for path in ("url", "download_url", "media_url"):
                check(outsider.get(url + current["loan_video"][path]), 404)
    with psycopg.connect(settings["LOS_DATABASE_URL"]) as db:
        assert db.execute("SELECT count(*), count(DISTINCT job_id) FROM loan_capture_videos").fetchone() == (6, 3)
    return loan_id


def main():
    recordings = {"webm": recording("webm"), "avi": recording("avi"), "vp8": recording("webm", codec="vp8"),
                  "release": recording("webm", shades=(120, 180))}
    with test_database(read_env()) as settings:
        for args in (("alembic", "upgrade", "head"), ("los.seed",)):
            command, options = backend(settings, *args)
            subprocess.run(command, **options, check=True)
        with server(settings) as url, httpx.Client(base_url=url + "/api/v1/") as staff, station_client(
                url, settings["LOS_STATION_ID"], settings["LOS_STATION_TOKEN"]) as machine:
            login(staff, settings["LOS_STAFF_USERNAME"], settings["LOS_STAFF_PASSWORD"])
            loan_id, final_pdf = exercise(settings, url, staff, machine, recordings)
            cumulative_id = exercise_cumulative(settings, url, staff, machine, recordings)
        with server(settings) as url, httpx.Client(base_url=url + "/api/v1/") as staff:
            login(staff, settings["LOS_STAFF_USERNAME"], settings["LOS_STAFF_PASSWORD"])
            loan = detail(staff, loan_id)
            assert loan["status"] == "closed" and evidence(staff, loan["station_report"]["station_pdf_url"]) == final_pdf
            assert check(staff.get(url + loan["release"]["result"]["video"]["download_url"]), 200).content == recordings["webm"]
            video = detail(staff, cumulative_id)["loan_video"]
            assert check(staff.get(url + video["download_url"]), 200).content == recordings["release"]
    print("Verified cumulative AV1 and legacy uploads, loan closure, report refresh, delayed revisions, validation, access and persistence.")


if __name__ == "__main__":
    main()
