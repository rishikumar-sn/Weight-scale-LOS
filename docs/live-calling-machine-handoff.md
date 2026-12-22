# Weight Scale machine integration

The LOS repository contains the server and administrator browser. Apply this handoff in the separate Weight Scale application that owns the camera, microphone UI and local capture workflow. An existing station can keep using `/station/check-in` without enabling calling. Calling is advertised through the [shared API](live-calling-api.md).

The available Weight Scale station snapshot uses Python's `CameraService` in `backend/app/hardware/camera.py`. The operator preview consumes the backend MJPEG stream, which makes `backend_camera` the appropriate mode for that version. Use the processed-frame access in `CameraService.snapshot_frame()` as the starting point for a bounded frame consumer and leave the capture thread as the sole hardware owner. Coordinate local ownership in `backend/app/main.py` with the existing loan and tare gates. Reuse the pairing credentials through the server-side connection code in `backend/app/services/los_station.py`, and keep polling and upload behavior in `LOSBridge`.

## Local resource ownership

1. Continue existing job check-ins, including while calling. Post authenticated `/calls/capabilities` on startup and every five seconds. Choose one supported `media_mode`; only report `local_idle: true` when the physical testbed and local operation manager are idle.
2. Extend the existing local operation mutex to cover jewellery capture, pledge tare, release tare and calls. Use `(call_id, reservation_generation)` as the key. Persist enough ownership metadata to reconcile a process restart. Prioritize any existing queued, active or reset-pending capture. Never stop a capture to ring or accept a call.
3. For an incoming call, render its caller and branch details and remaining ring time in the operator UI. On accept, atomically acquire the local call lease, post `local-ready`, then post `accept` using the latest version. If local acquisition fails, send `reject` with `local_busy`. For a station-initiated call acquire the local operation mutex first, create the call and immediately associate the returned generation and send `local-ready`. If creating fails, release that provisional hold. After a lost response, retry with the same UUID or inspect `/current`.
4. Offer the authorized Branch Admin and Super Admin group options. Display calling, decline, cancellation, no answer, connection and reconnect states from the API. Stop ringing on acceptance, cancellation, timeout or rejection. Use station history to surface missed calls. A callback to staff targets its authorized group and creates a new session.

## SDK wiring

Use the established LiveKit RTC SDK on the camera process and `livekit-client` in the browser as applicable. Keep enrollment credentials in the machine backend. The local browser asks the machine backend for a station UI room credential via an authenticated same-origin operation. The backend verifies ownership of the call and forwards the role-fixed request to LOS. Return only the short-lived station UI grant to the local browser. The Python camera role's JWT stays in the process that owns the camera.

| Mode | Machine camera | Machine operator browser |
| --- | --- | --- |
| `backend_camera` | Join as `station_camera`. Bridge frames from the existing camera owner to a LiveKit video source and publish one `camera` track. Disable subscription. | Join as `station_ui`. Publish microphone and selectively subscribe to the LOS administrator microphone. |
| `browser_camera` | Camera ownership stays in the operator browser. | Join as `station_ui`. Publish the existing camera stream's track plus microphone. Subscribe to LOS microphone. |

Configure 720p at 15–20 fps to start, with an upper video bitrate around 1.5 Mbps. Keep the testbed frame's aspect ratio, using the existing camera processing where appropriate. The local browser should use echo cancellation, noise suppression and automatic gain control, render remote microphone audio and offer a user-gesture audio unlock. Explicitly stop and dispose the call-specific microphone and camera publication on shutdown. If using an existing camera preview, detach the call consumer and let the physical camera owner manage the underlying stream's lifetime.

Report actual LiveKit connection and track readiness for both local roles where applicable. Include the subscribed LOS microphone SID and published testbed video SID when available. Keep intentionally muted microphones published. Request tokens only while accepted and after the local lease is acquired. After a full reconnect use a fresh scoped token. Re-check `/current` after a station process restart or WebSocket reconnect and acquire or restore the same local lease before resuming publishing. Keep the operation locked locally during interrupted media. If a fresh process cannot confirm local idle or recover ownership safely, leave the server reservation in place until local recovery completes.

When the call ends, disconnect both station participants, release or detach their media and release the local lease for that exact generation. Send authenticated `cleanup-complete` after the station is idle. If the LOS connection is down, retain enough state to retry the cleanup on reconnection. If the flag returns disabled, continue reconciling any existing session through shutdown and cleanup. If permissions, devices or the camera fail after acceptance, report the failure and show it to the operator. The operator can end with `device_failure`.

Use the [two-device acceptance procedure](live-calling-deployment.md#two-device-acceptance) before enabling calls at a branch.
