# EMBSYS LOS live calling API

All paths below are under `/api/v1/calls`. Calling is independent of loans and never creates a Loan ID. Every server timestamp is UTC. Keep the returned `state_version` and use the same `client_request_id` if an action's response was lost. Each new user action, including a callback, gets a new UUID.

## Authentication and visibility

LOS browsers use the existing same-origin `embsys_session` cookie. Native clients can use their existing bearer session. Machine daemons send the registered `X-Station-ID` and station bearer credential over TLS. Keep enrollment secrets in the station backend. The backend resolves branch scope, invitations, ownership and participant roles from its own records. Branch administrators see their own branch, Super Admin sees all branches, and machines see their own sessions. Only invited administrators can answer a group call. A station can only answer calls directed to it.

| Method | Path | Request and result |
| --- | --- | --- |
| GET | `/config` | Feature flag and heartbeat interval |
| GET | `/recipients` | Authorized machines and availability, or eligible administrator groups for a station |
| POST | `/` | `target_type`, optional `station_id` for LOS callers, and `client_request_id`. Returns the created snapshot with HTTP 201 |
| GET | `/current` | Current snapshot or JSON `null`. A machine can also recover a terminal session awaiting its local cleanup |
| GET | `/{call_id}` | Authorized snapshot |
| POST | `/{call_id}/accept`, `/reject`, `/cancel`, `/end` | `expected_version`, `client_request_id`, and optional reason. Returns the updated snapshot |
| POST | `/{call_id}/media-token` | `participant_role`. Returns `call_id`, `url`, `room_name`, `participant_identity`, `token`, and `expires_at` |
| POST | `/{call_id}/media-status`, `/heartbeat` | Participant role, `connection_state` and readiness flags. Returns the current snapshot |
| POST | `/capabilities` | Machine only. `media_mode` and `local_idle`. Returns `enabled` and `heartbeat_seconds` |
| POST | `/{call_id}/local-ready` | Machine only. `reservation_generation` and `local_idle: true`. Confirms the machine has atomically reserved idle local resources for this call |
| POST | `/{call_id}/cleanup-complete` | Machine only. Same body as `local-ready`. Confirms all local call resources have been released |
| GET | `/history` | Snapshots, newest first. Query parameters `q`, `branch_id`, `status`, `since` inclusive, `until` exclusive, `offset`, and `limit` (maximum 100) |
| GET | `/notifications` | Staff only. `{items, unread}`. Items include `id`, `type`, `created_at`, `read_at`, `dismissed_at` and `call` |
| POST | `/notifications/{id}/read`, `/notifications/read-all` | Staff only. Returns 204 |

Use the slashless path `/api/v1/calls` for call creation. `target_type` is `station` for LOS and `branch_admin` or `super_admin` for a machine. Omit `station_id` for machine requests. Mutation reasons include `user_ended`, `user_cancelled`, `declined`, `local_busy`, and `device_failure`. The server owns the resulting `end_reason`.

## Snapshot

```json
{
  "call_id": "4ffd15fc-5ce1-482a-a5d7-022c3a129ea3",
  "station_id": "EI-A-001",
  "branch_id": "BR-A",
  "initiator_type": "station",
  "initiator_id": "EI-A-001",
  "target_type": "branch_admin",
  "accepted_user_id": null,
  "status": "RINGING",
  "media_mode": "backend_camera",
  "state_version": 1,
  "requested_at": "2026-12-22T00:00:00Z",
  "expires_at": "2026-12-22T00:00:30Z",
  "accepted_at": null,
  "connected_at": null,
  "ended_at": null,
  "end_reason": null,
  "server_time": "2026-12-22T00:00:01Z"
}
```

Snapshots also include branch and machine display names, caller and accepted administrator names, deadline and heartbeat interval, and viewer-specific `outgoing`, `can_answer`, `can_cancel`, and `can_end`. Machine snapshots include `reservation_generation` and `cleanup_required` while the call owns its reservation. Derive remaining ring time from the difference between `expires_at` and `server_time` plus elapsed client time.

`RINGING` can transition to `CONNECTING`, `DECLINED`, `CANCELLED`, `MISSED`, or `FAILED`. The first acceptance records the exclusive administrator and opens the media setup window. `CONNECTING` can become `ACTIVE` or `ENDING`. An `ACTIVE` call can move to `RECONNECTING` and back, or end from either state. `ENDING` resolves to `COMPLETED`, `CANCELLED`, or `FAILED`. Terminal call status, version and outcome remain fixed while the worker tracks teardown. A group invitation can be dismissed individually while others keep ringing.

## Media and cleanup

Valid roles are `los_ui`, `station_ui`, and, in backend camera mode, `station_camera`. Tokens are restricted to the chosen room and role and expire after 45 seconds. Fetch a new one if a full SDK rejoin is needed. The server can return `503 room_pending` during provisioning. Retry within the connection deadline. Treat tokens as credentials and suppress their values in diagnostics.

Report `connection_state` as `connecting`, `connected`, `reconnecting`, `disconnected`, or `failed`. Send `video_ready` and `audio_ready` as booleans from actual SDK track events. For LOS, they denote subscription to machine video and machine microphone. For station UI, audio readiness denotes subscription to LOS microphone and video readiness denotes successful local publication in browser-camera mode. For station camera, video readiness denotes successful local publication. Send `audio_track_sid` and `video_track_sid` when available so LOS can correlate reported subscriptions and publications with LiveKit track IDs. During muted audio keep the microphone published and continue reporting audio subscription. Send a heartbeat with the same body every five seconds by default, and report changes promptly. LOS verifies active participant identities and expected track publications through the LiveKit room API and combines them with SDK subscription reports.

On `ENDING` or a terminal state, stop microphone and video publication, disconnect local participants, return to idle and send `cleanup-complete`. Repeat reconciliation after restart. LOS keeps the reservation until the station acknowledgement and the first confirmed LiveKit deletion, when required. A separate deletion pass verifies closure after issued tokens expire. Automatic room creation must be disabled on LiveKit.

## Events and errors

Open `wss://<LOS host>/api/v1/calls/events`. The browser authenticates by cookie. Native station clients supply the normal station headers during the upgrade. The browser must connect from the LOS origin. This socket sends business events only.

```json
{
  "event_id": "call-102:call.incoming",
  "type": "call.incoming",
  "call_id": "4ffd15fc-5ce1-482a-a5d7-022c3a129ea3",
  "state_version": 1,
  "timestamp": "2026-12-22T00:00:00Z",
  "payload": { "call": {} }
}
```

For call events `payload.call` holds the latest authorized snapshot. The envelope version identifies the recorded event and the snapshot may already be newer. Deduplicate by event ID and apply only snapshots at or above the last observed version for that call. `connection.ready` signals that clients should load `/current` and refresh their notifications. Also refresh on each reconnect and periodically when offline. The socket is a change feed backed by PostgreSQL, and REST remains authoritative if events are missed. Invalidation events `machine.availability_changed` and `notification.updated` can have null call identifiers and empty payloads.

Call event types include `call.incoming`, `call.ringing`, `call.accepted`, `call.answered_elsewhere`, `call.connecting`, `call.active`, `call.reconnecting`, `call.ending`, `call.completed`, `call.declined`, `call.cancelled`, `call.missed`, and `call.failed`.

Operational errors use `{"detail":{"code":"machine_busy","message":"The machine has an operation reserved."}}`. Status codes include 401 for authentication, 403 for permissions, 404 for an unavailable resource, 409 for a reservation or transition conflict, 410 for expiry, 429 for call request throttling, and 503 for disabled calling or unavailable media. Payload validation uses FastAPI's 422 response.
