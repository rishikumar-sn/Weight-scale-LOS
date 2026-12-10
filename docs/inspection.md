# Station inspection

Sign in as `super.admin` and open **Inspection** in LOS to see the stations across branches. The **Inspect** link on the existing **Stations** page opens the corresponding history. On the machine, open **Inspection** beside **Jewellery capture** and **Tare weight**. Both screens display the registered LOS station ID.

## Configure the station

Use the [fleet rollout guide](station-rollout.md) to install the updated USB bundle and pair each machine. LOS stores inspection data using the existing Alembic revision `0005`. The station's capture bridge and telemetry agent use the same enrollment. The standard Ubuntu and Windows launchers start telemetry with the paired app on port 5000. When the app and its managed agent stop together, LOS shows the station as stale after 60 seconds.

For monitoring that continues while the app is stopped, set `WEIGHT_INSPECTION_EXTERNAL=1` in the app launch environment and run the agent as a separate service under the same OS account. The independent agent can report an application fault when the app process is down. Run one telemetry agent per station. Use `--once` for a manual check while the managed agent is stopped.

```bash
.venv/bin/python scripts/inspection_agent.py --once
.venv/bin/python scripts/inspection_agent.py
```

On Windows, use `.venv\Scripts\python.exe`. The agent reads `/api/health` over loopback and reads the existing capture database using the branch time zone. It counts jewellery and tare capture records separately using the machine-monitoring convention. Each report includes the local day, sample time and elapsed OS uptime for the current boot. Use `--port`, `--database` and `--state` to override the defaults.

The reporting interval is 30 seconds. LOS marks inspection stale after 60 seconds without a fresh report. Before its first report, a station can show Online from job check-in. Its hardware fields show Unknown and the sample column says **No diagnostics received**. After the first report, Inspection shows the agent's last receipt time and the device sample time separately. The last sample remains visible during an outage. The agent retains unsent diagnostics in `data/inspection-outbox.sqlite3` and replays them after it sends a fresh heartbeat.

If no diagnostics arrive, check that the installed launcher starts the inspection agent under the same account and enrollment as the bridge. Run `inspection_agent.py --help` with the machine's Python to check the installed version. Older environment-only copies require `LOS_BASE_URL` ending in `/api/v1`, `LOS_STATION_ID` and `LOS_STATION_TOKEN` from the enrollment, plus `--timezone` and the machine backend's loopback port passed via `--port`. Run the agent once and check for HTTP 204 from `POST /api/v1/station/inspection/samples`. HTTP 401 indicates a credential or station ID issue, 404 points to the base URL or missing route, and 422 calls for checking the payload and machine clock. If reports arrive with faults or unknown states, inspect the machine's loopback `/api/health` for the app, camera and scale fields.

On the station, the app still shows the local camera preview, scale and app health during a LOS outage. The operator sees the last known assignment if one was cached. A preflight takes a fresh read-only snapshot and checks camera frames, scale freshness and app health. It leaves the camera and scale connections and capture state intact. An active LOS job, pending reset or local capture blocks preflight. A button-triggered scale can be connected while waiting for a press. In Inspection, a scale press updates the reading without triggering a capture.

The station UI reads pending uploads from the existing LOS bridge. The count includes staged results awaiting retry and confirmed evidence the bridge is currently preparing or uploading.

## API and storage

All LOS URLs below are relative to `/api/v1`. Machine telemetry uses the existing station credential. All staff-facing inspection routes require the super administrator role. Station assignment reads are read-only.

| Method | Route | Payload or result |
| --- | --- | --- |
| GET | `/station/inspection` | Station-authenticated. Returns `station_id`, `branch_code`, `timezone` and current `job` or null. Job fields are `job_id`, `operation`, `status` and `reset_pending`. |
| POST | `/station/inspection/samples` | Station-authenticated. Receives 1–100 samples under `samples` and returns HTTP 204. A sample more than 30 seconds ahead of LOS time is rejected. |
| GET | `/inspection/stations?branch_code=…` | Super administrator station list. The optional filter narrows results to one branch. Returns identity, connectivity, timestamps, device checks, uptime, daily capture counts and job operation/status. |
| GET | `/inspection/stations/{station_id}` | Returns `station`, `events`, `service` and `next_before`. Optional `from_date` and `to_date` are inclusive branch-local dates. `check_type` accepts `application`, `camera`, `scale` or `connection`. Pass the returned timestamp as `before` for older events. |
| POST | `/inspection/stations/{station_id}/service` | Records a `note` of up to 2,000 characters and optional ISO `next_due_date`. Returns HTTP 201 with the timestamp and staff author. The most recent service entry sets the current due date. An empty date clears it. |

Example diagnostic report:

```json
{
  "samples": [{
    "sampled_at": "2026-12-08T12:00:00+05:30",
    "checks": {"application": "ok", "camera": "ok", "scale": "waiting"},
    "uptime_seconds": 7200,
    "daily_captures": {"day": "2026-12-08", "jewellery": 12, "tare": 3}
  }]
}
```

The collector accepts fixed check states and aggregate counts. Camera frames, scale readings, loan IDs, customer names and evidence files stay out of telemetry. Use service notes for maintenance details only. The local `GET /api/inspection` and `POST /api/inspection/preflight` endpoints are loopback-only. They return the station's diagnostic states, sampling time, LOS connectivity, permitted job summary and pending upload count. The existing local video and live telemetry routes continue to serve the operator screen.

Revision `0005` adds `station_inspection_samples`, `station_inspection_heartbeats`, `station_inspection_connections` and `station_service_entries`. All four use the registered station ID as a foreign key. Sample replay deduplicates by station and timestamp. LOS derives fault and recovery events from dated state changes, including stale-to-online heartbeat recovery. The auxiliary machine-monitoring history database was absent from the available checkout. If it is available on the central monitoring PC, backfill its historical health samples through the authenticated sample endpoint after mapping machine IDs to the registered LOS station IDs and normalizing the check states. Historical samples do not advance the live heartbeat.

## Verification

```bash
.venv/bin/python scripts/verify_inspection.py --station-app /path/to/weightScaleinstall-flow/WEIGHT-INTEGRATION-APP
.venv/bin/python scripts/verify_release.py
```

The first check uses an isolated LOS database and simulated station health to verify batch enrollment, per-station assignment, branch permissions, a connected push-button scale, camera and scale faults, stale heartbeats, LOS outage and replay, and persisted service records. The second exercises jewellery, pledge, release, cancellation, closure and evidence replay through the existing station APIs. In the station app folder, run `scripts/verify_los_cancellation.py` with the installed Python to exercise station preflight, upload retries and tare cancellation with simulated hardware.

On the physical station, open Inspection with the camera live and the push-button scale connected. Run preflight while idle and confirm that a scale press refreshes the reading without creating a capture. Disconnect and reconnect the camera and scale separately. Check the local states and the dated LOS timeline. Stop telemetry for over a minute to check stale status, then restart it and verify recovery. Take LOS offline, repeat a preflight and confirm local diagnostics still work. Restore LOS and verify the reports arrive in date order. Finally use a fictional loan and test packet for jewellery, pledge and release, checking that preflight is blocked during active assignments and that the station's upload queue reconciles normally.
