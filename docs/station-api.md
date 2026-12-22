# EMBSYS LOS station API v1

Use the same API over WLAN or Ethernet. For synthetic data, set the station's LOS base URL to `http://192.168.29.57:8080/api/v1` on the demo WLAN or `http://192.168.1.1:8080/api/v1` on the direct Ethernet link. Configure an HTTPS base URL and trust its CA on the station for real data. The LOS assigns jobs by registered station ID and credential. A transport reconnect or IP change preserves the assignment.

## Authentication and routes

Every station request includes `X-Station-ID: EI-A-001` and `Authorization: Bearer <station-token>`. Transfer the token privately.

| Method | Path relative to `/api/v1` | Body | Successful response |
| --- | --- | --- | --- |
| GET | `/health` | None, public | `{"status":"ok","service":"EMBSYS LOS"}` |
| POST | `/station/check-in` | None | `{station_id,branch_code,timezone,last_seen_at,job,cancellation}` with at most one of `job` and `cancellation` populated |
| POST | `/station/jobs/{job_id}/acknowledge` | None | `{job}` with current job object |
| POST | `/station/jobs/{job_id}/acknowledge-cancellation` | None | `{job}` after the station has returned to idle |
| POST | `/station/jobs/{job_id}/check-pledge-packet` | JSON with the verified string `packet_id` | `{"available":true}` |
| POST | `/station/jobs/{job_id}/result` | Multipart manifest and files | `{job,duplicate}` with completed job and replay indicator |
| POST | `/station/jobs/{job_id}/video-result` | Multipart video update manifest, recordings and PDF | `{job_id,accepted:true,report_revision}` |

Example check-in:

```bash
curl --fail-with-body -X POST "$LOS_BASE/station/check-in" \
  -H "X-Station-ID: $LOS_STATION_ID" \
  -H "Authorization: Bearer $LOS_STATION_TOKEN"
```

```json
{
  "station_id": "EI-A-001",
  "branch_code": "BR-A",
  "timezone": "Asia/Kolkata",
  "last_seen_at": "2026-12-04T10:30:00Z",
  "job": {
    "job_id": "f23f0b07-0ec8-4d55-8d52-d952fb05f53c",
    "loan_id": "10000000",
    "los_loan_id": "BM4281-26-000001",
    "declared_piece_count": 1,
    "station_id": "EI-A-001",
    "operation": "capture_jewellery",
    "status": "queued",
    "created_at": "2026-12-04T10:29:58Z",
    "acknowledged_at": null,
    "completed_at": null,
    "cancelled_at": null,
    "station_reset_at": null,
    "reset_pending": false
  },
  "cancellation": null
}
```

Recommended polling interval is three seconds, including during capture. Two null fields mean idle. A queued or acknowledged job returned during check-in is the one active assignment for that authenticated station. Keep `job_id` as the durable assignment key and use the numeric string `loan_id` as the station's local session ID. Store `los_loan_id` with the assignment and display it anywhere the Machine app labels a LOS loan, including operator screens and report headers. Fall back to `loan_id` when talking to an older LOS that omits `los_loan_id`. New LOS loans use an ID such as `BM4281-26-000001`, and older loans have the same value in both fields. The station's `POST /api/sessions` can open or resume a session with `{"session_id":"10000000","declared_piece_count":1}`. Dispatch on `job.operation`. `capture_jewellery` opens jewellery capture, `pledge` opens pledge tare for the completed jewellery session, and `release` opens release tare for the original pledged session. Wait for acknowledgement with status `acknowledged` before allowing capture workflows.

Example acknowledgement:

```bash
curl --fail-with-body -X POST "$LOS_BASE/station/jobs/$JOB_ID/acknowledge" \
  -H "X-Station-ID: $LOS_STATION_ID" \
  -H "Authorization: Bearer $LOS_STATION_TOKEN"
```

This returns HTTP 200 with `{"job": {...}}`. The enclosed job has the fields shown in check-in, status `acknowledged`, and a populated `acknowledged_at`. An acknowledgement replay returns the current status and original timestamp, including `completed` if the result was already committed.

## Cancel or revoke capture

Staff can cancel a queued jewellery, pledge or release request or revoke one the station has acknowledged. The same request ID becomes terminal with status `cancelled`. Any late acknowledgement returns HTTP 200 with the cancelled job. Late result uploads for that job return HTTP 410. If completion wins the race with cancellation, the staff cancellation returns HTTP 409 and the completed evidence remains valid.

For a queued cancellation, no station reset is required. For an acknowledged cancellation, check-in returns `job: null` and the cancelled job under `cancellation`, with `cancelled_at`, `reset_pending: true` and `station_reset_at: null`. Match the assignment by `job_id` and handle `capture_jewellery` alongside `pledge` and `release`. Stop that job's capture and confirmation UI, ignore late callbacks, and suppress its pending uploads across restarts. Clear or invalidate provisional results for that exact job so a new request for the same local session starts cleanly. Return to idle before acknowledging the reset.

```bash
curl --fail-with-body -X POST "$LOS_BASE/station/jobs/$JOB_ID/acknowledge-cancellation" \
  -H "X-Station-ID: $LOS_STATION_ID" \
  -H "Authorization: Bearer $LOS_STATION_TOKEN"
```

The response contains `{"job": {...}}` with `status: "cancelled"`, `reset_pending: false` and a recorded `station_reset_at`. This endpoint is idempotent. A job that was never acknowledged returns its cancelled state without a reset timestamp. Check-in repeats pending cancellations across disconnects and restarts. LOS keeps the station reserved until it records the reset. If the station cannot acknowledge, staff can physically check that the station has exited the cancelled capture and use **Confirm station idle**. LOS records who confirmed it. A subsequent request gets a fresh job ID. The loan retains its prior state and any earlier committed evidence.

## Upload completed jewellery evidence

Send one text field named `manifest` containing UTF-8 JSON and add one file part per media reference. Keep each manifest key and corresponding file field name unique. Field names are ASCII letters, digits, underscores or hyphens, begin with a letter, and contain at most 64 characters. Submitted filenames have no effect on stored URLs.

```json
{
  "synthetic": false,
  "items": [
    {
      "item_number": 1,
      "jewellery_type": "Ring",
      "weight_g": 4.320,
      "captured_at": "2026-12-04T16:01:10+05:30",
      "photo": "item_1"
    }
  ],
  "group_photos": [
    {
      "captured_at": "2026-12-04T16:02:10+05:30",
      "combined_weight_g": 4.320,
      "photo": "group_1"
    }
  ],
  "station_pdf": "station_report"
}
```

```bash
curl --fail-with-body "$LOS_BASE/station/jobs/$JOB_ID/result" \
  -H "X-Station-ID: $LOS_STATION_ID" \
  -H "Authorization: Bearer $LOS_STATION_TOKEN" \
  --form-string "manifest=$(cat manifest.json)" \
  -F "item_1=@item-1.jpg;type=image/jpeg" \
  -F "group_1=@group-1.jpg;type=image/jpeg" \
  -F "station_report=@station.pdf;type=application/pdf"
```

Send exactly the declared count of items, numbered once each from 1 through that count. Each has a jewellery type, finite nonnegative measured grams and a timezone-aware capture timestamp. Include 1–20 group photos, each with a timezone-aware capture timestamp. Set `combined_weight_g` to null or omit it if the station did not measure it. Include the station PDF. Set `synthetic` to true for simulator evidence. The browser labels synthetic captures in the detail and register.

The LOS jewellery table uses the crops embedded beside the matching `J1`, `J2`, etc. rows of the station PDF's `S/N` and `Image` columns. It falls back to each item's uploaded `photo` if the station report layout does not provide an extractable crop. For a station with a different PDF layout, send the individual jewel crop in each item's `photo` part and use `group_photos` for the full group image.

JPEG/PNG photos may contain up to 24 million pixels and 12 MiB per file. The PDF limit is 32 MiB. The manifest limit is 1 MiB and the complete multipart request limit is 256 MiB. Set `Content-Length`; use a multipart SDK that computes it from file sizes. Compress photos as needed to keep a 999-piece submission within the total limit.

Successful submission returns HTTP 200:

```json
{
  "job": {
    "job_id": "f23f0b07-0ec8-4d55-8d52-d952fb05f53c",
    "loan_id": "10000000",
    "los_loan_id": "BM4281-26-000001",
    "declared_piece_count": 1,
    "station_id": "EI-A-001",
    "operation": "capture_jewellery",
    "status": "completed",
    "created_at": "2026-12-04T10:29:58Z",
    "acknowledged_at": "2026-12-04T10:30:02Z",
    "completed_at": "2026-12-04T10:32:12Z"
  },
  "duplicate": false
}
```

## Upload confirmed pledge tare

A pledge is a separate job with `operation: "pledge"` and its own `job_id`. It references the same Loan ID as the completed jewellery job. Acknowledge it before capture. On the machine, select the existing session and capture the packet in **Pledge tare**. The local station API is `POST /api/tare-captures` with `{"mode":"pledge","session_ref":123}`, where `session_ref` is the station's numeric reference for that Loan ID.

After recognizing the packet identifier, send `packet_id` to `POST /station/jobs/{job_id}/check-pledge-packet` before showing the confirmation control. LOS checks active loans across all stations and branches. Both this check and the final result upload return HTTP 409 with `detail.code` set to `packet_in_use` if another active loan holds the packet. LOS checks again at upload to handle competing pledges. The loan stays Draft and the same job stays acknowledged. Discard any provisional confirmation and pending upload for the rejected capture, and immediately reopen capture on the same job. Trigger one fresh scan on continuous-reading scales. On ACZET, prompt for a fresh scale-button reading. If the same packet is still present, prompt the operator to replace it and capture again. The packet becomes available for a new pledge after the last active loan using it closes.

Send the result to the same `POST /station/jobs/{job_id}/result` endpoint using the **pledge job ID**. Supply one `manifest` text field and the JPEG/PNG file named by `photo`. Set `confirmed` to true only once the operator has confirmed the capture.

```json
{
  "confirmed": true,
  "verification_result": "MATCH",
  "verification_message": "Packet PKT-00123 verified for this session.",
  "weight_g": 70.410,
  "captured_at": "2026-12-04T16:04:05+05:30",
  "packet_id": "PKT-00123",
  "barcode": "PKT-00123",
  "printed_packet_number": "PKT-00123",
  "photo": "pledge_photo",
  "station_pdf": "station_report"
}
```

Send the recognized identifier as `packet_id` and supply the readings in their corresponding fields. Use `OCR_ONLY` for `printed_packet_number` alone, `BARCODE_ONLY` for `barcode` alone, or `QR_ONLY` for `qr_code` alone. Use `MATCH` when two or more readings agree. Each reading must equal `packet_id`. Omit missing readings or send them as `null` or empty strings. Identifiers are strings of up to 160 characters and retain leading zeros. LOS rejects missing or conflicting evidence with HTTP 422 and leaves the job acknowledged and the loan in Draft.

`verification_message` is optional and may contain the station's displayed verification text (up to 500 characters). Send the measured `weight_g` and the original, timezone-aware `captured_at` from the verified tare. Use that same capture time for confirmation and upload retries. The photo limit is 12 MiB and 24 million pixels.

Attach the updated full station report for this loan after pledge tare as the PDF part named by `station_pdf`. The PDF field name must differ from the photo field name. The PDF limit is 32 MiB. LOS also accepts photo-only uploads from older station clients.

```bash
curl --fail-with-body "$LOS_BASE/station/jobs/$PLEDGE_JOB_ID/result" \
  -H "X-Station-ID: $LOS_STATION_ID" \
  -H "Authorization: Bearer $LOS_STATION_TOKEN" \
  --form-string "manifest=$(cat pledge-manifest.json)" \
  -F "pledge_photo=@pledge-packet.png;type=image/png" \
  -F "station_report=@pledge-station.pdf;type=application/pdf"
```

A successful response has HTTP 200 and `{"job": {...}, "duplicate": false}`. The enclosed job has `operation: "pledge"`, `status: "completed"`, and a populated `completed_at`. LOS commits the verified result, photo, any attached PDF, audit event and Active loan status in one transaction. Replaying the same manifest and files returns `duplicate: true`.

## Capture and upload confirmed release tare

LOS assigns a separate `release` job to the station that recorded the verified pledge. `expected_packet_number` is the original pledge result's `packet_id`. This field is included in release job objects in check-in, acknowledgement, result, staff start and loan detail responses.

```json
{
  "station_id": "EI-A-001",
  "last_seen_at": "2026-12-05T10:30:00+00:00",
  "job": {
    "job_id": "35e2ca1a-5cf3-42e9-aabb-58d09de87533",
    "loan_id": "10000000",
    "los_loan_id": "BM4281-26-000001",
    "declared_piece_count": 1,
    "station_id": "EI-A-001",
    "operation": "release",
    "status": "queued",
    "created_at": "2026-12-05T10:29:58+00:00",
    "acknowledged_at": null,
    "completed_at": null,
    "expected_packet_number": "000123",
    "cancelled_at": null,
    "station_reset_at": null,
    "reset_pending": false
  },
  "cancellation": null
}
```

Resolve the original local session by the string `loan_id`. Use its numeric `session_ref` to invoke the machine's release capture with `POST /api/tare-captures` and `{"mode":"release","session_ref":123}`. Apply the same recognition rules as for pledge and compare the recognized `packet_id` to `expected_packet_number`. Present the observed identifiers, weight and image for operator confirmation. Use the fresh release capture and its observed values in the upload.

```json
{
  "confirmed": true,
  "verification_result": "MATCH",
  "verification_message": "Barcode and printed packet number verified.",
  "weight_g": 13.125,
  "captured_at": "2026-12-05T16:00:30+05:30",
  "packet_id": "000123",
  "barcode": "000123",
  "printed_packet_number": "000123",
  "photo": "release_photo",
  "station_pdf": "station_report"
}
```

```bash
curl --fail-with-body "$LOS_BASE/station/jobs/$RELEASE_JOB_ID/result" \
  -H "X-Station-ID: $LOS_STATION_ID" \
  -H "Authorization: Bearer $LOS_STATION_TOKEN" \
  --form-string "manifest=$(cat release-manifest.json)" \
  -F "release_photo=@release-packet.png;type=image/png" \
  -F "station_report=@release-station.pdf;type=application/pdf"
```

Use the pledge field mappings and limits for release. LOS trims surrounding whitespace from identifiers. The case-sensitive comparison of submitted `packet_id` to the stored pledge preserves leading zeros. LOS requires the boolean `true` for confirmation, a finite weight from 0 to 1,000,000 grams, a timezone-aware capture timestamp and one readable JPEG or PNG file. The photo is limited to 12 MiB and 24 million pixels. `verification_message` is optional. LOS retains the weight for review. Weight comparison and tolerance are pending agreement on the physical tare procedure.

Attach the updated full station report for this loan after release tare using the same `station_pdf` format as pledge.

HTTP 200 returns `{"job": { ... }, "duplicate": false}`, with the release job's `status` set to `completed` and its original `acknowledged_at` plus `completed_at`. The loan stays Active until staff confirm closure. An identical upload returns the same completed job, including its timestamps, with `duplicate: true`, even after staff close the loan.

## Transitions, recovery and errors

- **Queued** is created by authorized staff. Repeated starts of the same operation on the same loan reuse its job. Starting a new job at a busy station is rejected with HTTP 409.
- **Acknowledged** means the station accepted the job. After an application restart, use check-in to recover the same assignment. Open the original local capture session so existing work can continue.
- **Completed** is committed together with the evidence and audit event. Jewellery completion leaves the loan in Draft. Verified pledge completion moves it to Active. Verified release completion keeps the loan Active and makes it eligible for staff closure. The next check-in can return idle or a new assignment.
- **Closed** is a loan status recorded by LOS when authorized staff confirm closure after release completion. The release job stays completed and all evidence remains available from the loan.
- Keep a durable local copy of the finalized manifest and file bytes until the result endpoint returns HTTP 200. Retry the same job, manifest and file bytes after a timeout, disconnect or server error. A committed job returns `duplicate: true` on identical replay and never creates a second result. The multipart boundary and filenames may change. A different, otherwise valid submission for a completed job returns HTTP 409.
- An acknowledged job remains assigned through a station outage. It is not assigned to another station when the last-seen status expires.

| HTTP code | Meaning and recovery |
| --- | --- |
| 400 | Malformed multipart request. Correct the encoding. |
| 401 | Missing or invalid station registration credentials. Check enrollment. |
| 404 | The job does not exist for this authenticated station. Check the job ID and station registration. |
| 409 | Acknowledge first, check the loan's eligibility for pledge or release, or reconcile a completed job whose otherwise valid submitted data differs. |
| 410 | Result upload for a cancelled job. End that job locally and reconcile check-in for any pending station reset. |
| 411 / 413 / 415 | Supply Content-Length, fit the upload limits, and use multipart/form-data. |
| 422 | Fix the manifest, verification result, count, timestamps or evidence files. The job remains acknowledged. |
| 5xx / timeout | Keep the manifest and files. Retry with backoff. |

Release errors use a JSON `detail` field, for example:

| HTTP | `detail` | Recovery |
| --- | --- | --- |
| 409 | `Acknowledge the job before submitting results.` | Acknowledge the same job ID. |
| 422 | `Confirm the release tare before uploading it.` | Obtain operator confirmation on the same job. |
| 422 | `Supply at least one recognized identifier. All readings must agree with the packet number.` | Capture the packet again and verify the observed identifiers. |
| 422 | `Release packet number does not match the original pledge packet number.` | Check the physical packet against the original pledge, then capture again on the same job. |
| 422 | `Supply exactly one distinct file for every manifest reference.` | Send one file part for each distinct file name referenced in the manifest. Invalid fields and invalid media also return 422 with details. |
| 409 | `This job already has a different completed submission.` | Reconcile with LOS. The accepted evidence and completion timestamp are retained. |

After a release result is rejected with HTTP 422 before completion, the release job stays acknowledged, the loan stays Active and the station can submit corrected evidence under the same job ID.

## Staff API for web and Android

The web UI uses a private same-origin session cookie. Android can post `{"username":"...","password":"...","client":"native"}` to `/auth/login` and send the returned `access_token` as `Authorization: Bearer ...`. Sessions expire after 12 hours. Call `POST /auth/logout` to revoke the current session. All paths below are relative to `/api/v1`.

| Method | Path | Request and response |
| --- | --- | --- |
| GET | `/auth/me` | Signed-in staff ID, username, and name |
| GET | `/branches` | Branches with `code`, `name`, and IANA `timezone` |
| GET | `/stations` | Branch-scoped station status, last check-in, and current job |
| POST | `/loans` | Form fields `branch_code`, `customer_name`, and `declared_piece_count`. Optional multipart file `customer_photo` accepts still JPEG, PNG, WebP, AVIF, HEIC/HEIF, BMP, GIF, and TIFF up to 12 MiB and 24 million pixels. LOS stores new customer photos as JPEG. Returns HTTP 201 and the draft. |
| GET | `/loans?q=Juniper&limit=30` | `{loans,next_before,counts}`. Pass `next_before` as the next request's `before` value. `counts.active` is the number of Active loans. `counts.registered` includes drafts, Active and Closed loans. Both counts cover the user's assigned branches and are independent of search and pagination. |
| GET | `/loans?status=active&q=000123` | Active loans in the staff member's branches. With `status=active`, a nonempty `q` matches the full Loan ID or original pledge packet number exactly, after trimming. Rows include `pledge_packet_number`. Omit `q` to browse all Active loans. Uses the same paging fields. |
| GET | `/loans/{loan_id}` | Loan, jewellery `job`, `history`, and `result`, plus `pledge` and `release` (each null or an object with its own `job`, `history`, and `result`). `tare_timing` contains `pledge_captured_at`, `release_captured_at`, and `elapsed_seconds`. Its values are null until the corresponding evidence is accepted. `closure` is null or contains `closed_by`, `closed_by_name`, and `closed_at`. |
| POST | `/loans/{loan_id}/capture-jewellery` | Empty body. Returns `{job,reused}`. HTTP 409 when the station is busy with another job. |
| POST | `/loans/{loan_id}/capture-pledge-tare` | Empty body. Requires a draft with completed jewellery. Returns `{job,reused}`, including for a retry after completion. HTTP 409 if the loan is ineligible or the station is busy. |
| POST | `/loans/{loan_id}/capture-release-tare` | Empty body. Requires an Active loan with verified pledge evidence and its original station enabled. Returns `{job,reused}`. A repeat returns the existing job and `reused: true`, including after closure. |
| POST | `/loans/{loan_id}/jobs/{job_id}/cancel` | Empty body. Cancels a queued or acknowledged jewellery, pledge or release request. Returns `{job,reused}`. Completed requests return 409. Each repeat targets the same ID, even if a replacement exists. |
| POST | `/loans/{loan_id}/jobs/{job_id}/confirm-station-idle` | JSON body `{"confirmed":true}` after physically verifying the station has exited the cancelled capture and is idle. Records the staff confirmation, releases the station, and returns `{job}`. |
| POST | `/loans/{loan_id}/close` | JSON body `{"confirmed":true}` after explicit staff confirmation. Requires an Active loan with a completed, verified release result. Returns HTTP 200 as shown below. |
| GET | `/loans/{loan_id}/report.pdf` | Branch-authorized report with a branded customer summary on page one, followed by the highest-stage station PDF. The summary links to the current cumulative video when available. Responses use `Cache-Control: private, no-store`. Add `?download=true` for an attachment. Original result PDFs remain available at their result's `station_pdf_url`. The selected report is available at `station_report.station_pdf_url`. |
| GET | `/media/{media_id}` | Private bytes for the authorized branch. The station PDF is served as a download. |

Result records expose each submitted photo as `photo_url` and retain its multipart name as `photo_field` on new captures. The original `station_pdf` is exposed as `station_pdf_url`. Loan details return `station_report` for the selected PDF and `loan_video` for the current cumulative recording. Legacy per-capture recordings are still exposed as `video` metadata on their original captures. Media and video URLs require the staff session. Render capture timestamps in the loan's `timezone`. OpenAPI is available at `/docs`.

```bash
curl --fail-with-body -X POST "$LOS_BASE/loans/$LOAN_ID/capture-release-tare" \
  -H "Authorization: Bearer $STAFF_TOKEN"

curl --fail-with-body "$LOS_BASE/loans/$LOAN_ID/close" \
  -H "Authorization: Bearer $STAFF_TOKEN" \
  -H "Content-Type: application/json" \
  --data '{"confirmed":true}'
```

```json
{
  "loan_id": "BM4281-26-000001",
  "status": "closed",
  "closure": {
    "closed_by": 1,
    "closed_by_name": "Demo Operator",
    "closed_at": "2026-12-05T10:35:12.123456+00:00"
  },
  "reused": false
}
```

Repeat a confirmed close request to recover after an ambiguous response. HTTP 200 returns `reused: true` with the original closer and closure timestamp.

| HTTP | Staff start and close errors |
| --- | --- |
| 401 | `Staff sign-in required.` Station credentials are for station endpoints. |
| 404 | `Loan not found.` This also covers a loan outside the staff member's assigned branches. |
| 409 | `Release tare requires an active loan.`, `Verified pledge evidence is required before starting release tare.`, `The original pledge station is disabled.`, or `The station is busy with loan 10000001.` |
| 409 | `Verified release tare is required before closing the loan.` or `Only an active loan can be closed.` |
| 422 | `Confirm loan closure.` for `false`. Missing confirmation or a value other than a JSON boolean produces a field validation error. |

## Station inspection

Inspection adds separate station-authenticated diagnostics and branch-scoped staff history. See the [Inspection API and deployment guide](inspection.md) for payloads, health states, sample replay, service records and the operator preflight.

Staff can send `{"station_id":"EI-A-002"}` to `POST /loans/{loan_id}/capture-jewellery` to choose an enabled station in the loan's branch. The API requires the selection when the branch has multiple enabled stations. A request without a body still works for a branch with one enabled station. A retry for the same station reuses the job. A different selection after assignment returns HTTP 409. Pledge uses the original jewellery station. Release uses the original verified pledge station.

## Cumulative loan video uploads

The station uploads photos, weights and the initial PDF to `/station/jobs/{job_id}/result` as soon as confirmation is complete. Jewellery, pledge, release and loan closure can proceed while video compression or delivery is pending. The station submits cumulative video and the revised PDF to `/station/jobs/{job_id}/video-result` with the same credentials and a completed job that belongs to that station.

Send the `manifest` as JSON text, `loan_video` as `loan_video.webm` with MIME type `video/webm`, and `station_report` as `application/pdf`. The video must contain AV1 and be smaller than 200,000 bytes. The PDF may be up to 32 MiB.

```json
{
  "job_id": "f23f0b07-0ec8-4d55-8d52-d952fb05f53c",
  "video_scope": "loan",
  "report_revision": 2,
  "report_stage": "pledge",
  "station_pdf": "station_report",
  "videos": [
    {"video": "loan_video", "format": "webm", "scope": "loan", "capture_ids": ["capture_first", "tare_pledge_second"]}
  ],
  "report_video_refs": [
    {"job_id": "f23f0b07-0ec8-4d55-8d52-d952fb05f53c", "video": "loan_video"}
  ]
}
```

`capture_ids` records the station's chronological capture order and may include retained attempts without a photo accepted by LOS. LOS resolves the loan from the authenticated job. The video and PDF commit together. Revisions are local to each job, starting at 2 for follow-up uploads. Identical retries return the same HTTP 200 acknowledgement. Different content for an accepted job and revision receives HTTP 409. LOS stores delayed cumulative revisions and ranks the current video by report stage, then capture coverage within the stage.

Staff can open `/reports/station-jobs/{job_id}/videos/loan_video` for authenticated playback, add `?media=true` for the WebM bytes, or add `?download=true` to download the file. The merged LOS PDF uses the latest stage's report pages and keeps its best available cumulative video link as later stages finish.

## Legacy per-capture uploads

The same follow-up endpoint accepts the older multipart manifest with one video part for each entry and the updated PDF referenced by `station_pdf`.

```json
{
  "job_id": "f23f0b07-0ec8-4d55-8d52-d952fb05f53c",
  "report_revision": 2,
  "report_stage": "jewellery",
  "station_pdf": "station_report",
  "videos": [
    {"capture_id": "20261221_105500_a1b2c3d4", "photo": "item_1", "video": "item_1_video", "format": "webm"}
  ],
  "report_video_refs": [
    {"job_id": "f23f0b07-0ec8-4d55-8d52-d952fb05f53c", "video": "item_1_video"}
  ]
}
```

Match the original photo field by appending `_video`. The machine sends `item_N`, `group_N`, `pledge_photo` and `release_photo`. Upload up to 100 recordings in one batch. New WebM recordings must use AV1 and be smaller than 200,000 bytes. Legacy AVI recordings must be smaller than 500,000 bytes and may omit `format`. The existing 32 MiB station PDF and 256 MiB multipart limits apply.

The original PDF is revision 1. Submit increasing revision numbers for each job using the legacy format. The report stage is `jewellery`, `pledge` or `release` and may include a later completed operation of the same loan. List all delivered video references represented in the updated PDF, including references to other jobs of that loan. All clips and the PDF commit together. Conflicting content or stale, previously unaccepted legacy revisions receive HTTP 409.

A successful response is HTTP 200 with `{"job_id":"f23f0b07-0ec8-4d55-8d52-d952fb05f53c","accepted":true,"report_revision":2}`.

For both upload formats, invalid references or files receive HTTP 422, excessive file sizes receive HTTP 413, invalid credentials receive HTTP 401 and jobs assigned to a different station receive HTTP 404.

Staff playback links use `/reports/station-jobs/{job_id}/videos/{video_field}` on the LOS origin. Add `?media=true` for the authenticated video bytes or `?download=true` to download the recording. WebM uses native browser playback. AVI can be downloaded for playback in a compatible player. All routes enforce the same loan branch permissions as photos and PDFs.
