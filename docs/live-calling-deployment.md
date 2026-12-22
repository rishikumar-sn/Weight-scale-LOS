# Self-hosted live calling deployment

Use a separate, private LiveKit service. The repository's primary Compose stack still runs PostgreSQL and LOS. The examples below use a Linux media host on the Tailnet with a stable Tailscale address and a private TLS endpoint. The Media host can be the existing LOS host.

## Deploy

1. Back up the LOS database using the existing deployment procedure. Run `alembic upgrade head` using the LOS database connection, or use the existing LOS Compose startup to apply migrations. Leave `LIVE_CALLS_ENABLED=0` during rollout. Migration `0014` copies the current capture reservations and installs a trigger to follow legacy capture transitions.
2. Copy `deployment/livekit/livekit.example.yaml` to `deployment/livekit/livekit.yaml`. Replace the Tailnet IPv4 placeholders with the media host's address. Generate a LiveKit API key and a random secret, then place the pair in the local YAML and matching LOS backend environment. Restrict these files to the service account or use your production secret manager. The Compose manifest pins LiveKit v1.14.1. [LiveKit release](https://github.com/livekit/livekit/releases/tag/v1.14.1)
3. Set up host firewall and Tailnet grants before starting the media process. Limit ICE TCP `7881`, multiplexed ICE UDP `7882`, and TURN UDP `3478` to authorized device and administrator networks. The signaling listener is bound to `127.0.0.1:7880`. Keep auto-create disabled, so an old join token cannot recreate a deleted room. Keep the LOS and SFU clocks synchronized. [LiveKit ports](https://docs.livekit.io/transport/self-hosting/ports-firewall/)
4. Start LiveKit and use an unused private HTTPS port for its separate signaling route. Run `tailscale serve status` first. The example commands below use 8443 and leave the existing LOS listener and paths in place. Configure private Serve and use its issued HTTPS hostname for `LIVEKIT_URL`. Use Serve inside the Tailnet. [Tailscale Serve reference](https://tailscale.com/docs/reference/tailscale-cli/serve)
5. Fill in `.env.live-calling.example` settings in the LOS backend's private environment. `LIVEKIT_URL` is the URL reached by clients. `LIVEKIT_API_URL` is reached by the LOS process. For native LOS on the media host, use `http://127.0.0.1:7880`. For the existing bridged LOS container, use the private Serve HTTPS URL and check DNS and TLS from that container. Alternatively use an explicitly private management listener and a restricted backend network.
6. For browser WebSockets and mutating requests, the LOS HTTPS reverse proxy must preserve the original host and signal the HTTPS scheme. Configure Uvicorn's `FORWARDED_ALLOW_IPS` for the specific trusted LOS proxy. Check that both the LOS and LiveKit endpoints use certificates the clients trust.
7. Deploy the updated machine application following the [machine handoff](live-calling-machine-handoff.md). Set `LIVE_CALLS_ENABLED=1` and restart LOS. Check that the directory lists reporting stations and that the station can retrieve its administrator groups.

```sh
docker compose -p embsys-media -f deployment/livekit/compose.yaml up -d
tailscale serve status
tailscale serve --bg --https=8443 http://127.0.0.1:7880
tailscale serve status
```

The supplied config provides TURN over UDP. For sites where only outgoing TLS is usable, configure TURN/TLS with a certificate matching its private hostname, and an authorized direct or layer 4 listener. LiveKit documents port 443 for direct TURN/TLS. Use a separate IP or node if 443 already serves LOS HTTPS. Add the corresponding private firewall and Tailnet rules and test the relay from the affected branch. HTTPS/WSS Serve carries signaling, while ICE TCP, ICE UDP and TURN use their own reachable listeners. [LiveKit TURN deployment](https://docs.livekit.io/transport/self-hosting/deployment/)

## Two-device acceptance

Use one registered Weight Scale machine with the updated machine application and one LOS workstation on the branch network. Use a headset or separate rooms to reduce feedback. Use a second LOS browser profile for concurrent administrator tests.

1. From both devices, verify the LOS URL and LiveKit hostname resolve and TLS validates. Check Tailnet reachability to the media host and check `7881/tcp` connectivity. During a call, confirm the selected ICE candidate pair and protocol in browser WebRTC diagnostics. Check for UDP initially and verify the planned TCP or relayed fallback during a permitted network test.
2. As Branch Admin, check the machine directory, branch scope, online status, timestamp and availability. Start a jewellery capture and confirm calling is disabled. Cancel the capture, confirm local idle through the existing station workflow, and verify calling is available again.
3. Call the machine. Before acceptance confirm that the microphone and camera are idle. Decline, cancel and allow a third request to expire after 30 seconds. Check call history, unread counts, mark-as-read actions and Call Again creating a new session. Repeat from the machine to Branch Admin and Super Admin groups. Have one administrator decline and another accept. Verify other invitees lose the ability to answer.
4. Accept a call. On LOS choose **Join and enable microphone**. Verify that LOS prompts for a microphone and that the testbed video has uncropped edges. Speak both directions and confirm muting either microphone leaves the call active. Switch audio devices when supported. Deny microphone access and block autoplay in a separate try, then restore permission and try the explicit audio controls. Enter and exit full screen and verify the call continues.
5. Measure actual frame rate, resolution, packet loss and round-trip time at the branch without capturing customer data. Disconnect the station briefly and check recovery within 30 seconds. Repeat with a longer interruption and confirm failure and retained machine exclusion. Restore the station and confirm its cleanup before starting a new loan capture.
6. Restart only LOS during ringing and during an active call. Check timeout and session restoration respectively. End the call, verify that the machine's local media stops, the room is deleted and the machine becomes available after cleanup.
7. Repeat the media checks for each camera mode you plan to enable at the branch. Record the device, browser, SDK version, connection route and observed behavior in the rollout notes.

## Automated checks

Use a disposable migrated PostgreSQL instance and keep test credentials separate. The call suite uses a controlled room service and real PostgreSQL, HTTP and WebSocket paths. The browser suite uses a controlled RTC test double for device and playback UI behavior. The existing loan suite starts isolated LOS processes and exercises jewellery, pledge and release paths.

```sh
LOS_CALL_TEST_DATABASE_URL=postgresql://... .venv/bin/python scripts/verify_live_calls.py
LOS_DATABASE_URL=postgresql://... .venv/bin/python scripts/verify_release.py
cd frontend
npm ci
npx playwright install chromium
npm run test:calls
npm run build
```

## Rollback

Set `LIVE_CALLS_ENABLED=0` and restart LOS. Leave PostgreSQL, the machine cleanup integration and LiveKit reachable until outstanding calls drain. The worker cancels ringing calls and terminates accepted ones. Verify that the following two counts are zero:

```sql
SELECT count(*) FROM machine_operation_reservations WHERE operation_type = 'call';
SELECT count(*) FROM video_call_sessions WHERE room_requested AND room_closed_at IS NULL;
```

Stop the separate media Compose project and remove only its private Serve listener, for example `tailscale serve --https=8443 off` for the deployment above. Keep the migration applied when the flag is off to retain audit history. A schema downgrade to `0013` discards call history and requires a database backup and a drained system. Use it only for an explicitly approved schema rollback. Existing loan endpoints remain available throughout feature-flag rollback.

To exercise the same room service and grants against a real isolated SFU using synthetic RTC sources, install the optional Python RTC SDK (`pip install 'livekit>=1,<2'`), set the LiveKit variables to the test server, and run `.venv/bin/python scripts/verify_livekit_media.py`. The smoke test opens temporary rooms in both media modes, checks expected SDK subscriptions, and deletes the rooms. Use `LIVEKIT_TEST_RTC_URL=ws://127.0.0.1:<port>` solely for a loopback test listener.
