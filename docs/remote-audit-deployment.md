# Remote audit deployment

Deploy the LOS backend and frontend from the same feature revision. Keep the existing [LiveKit deployment](live-calling-deployment.md) and station enrollment in place. Start with the feature flag disabled.

## Database and application rollout

1. Back up PostgreSQL using the existing deployment procedure. Migration `0015` adds remote audit sessions, loan links, actions, messages, templates, weight evidence, image evidence, report versions, weight policies and an unlogged per-call cache. It adds a station capability version and seeds 34 translated templates. It does not backfill or modify existing call and loan records.
2. Run `alembic upgrade head` from `backend/` using the existing `LOS_DATABASE_URL`. The backend container already invokes this command before serving requests. Run `alembic current` and confirm `0015`. Deploy the frontend built with `npm ci` and `npm run build` from `frontend/`.
3. Enable the feature in a pilot environment. Upgrade and validate one machine using the [machine handoff](remote-audit-machine-handoff.md). Older machines remain available for ordinary calls.
4. As Super Admin, configure tolerances and stability policies in **Remote Audit Settings** per target and scale precision. No verification tolerance is seeded. Review the English, Tamil, and Hindi quick-chat templates with operators. Ensure the PDF runtime has fonts for their scripts. The container includes Noto Core.
5. Run an audit against an existing test loan. Verify the active-call UI, branch-scoped lookup, machine capture, evidence access, report download and recovery after interruption. See the [API contract](remote-audit-api.md).

| Environment variable | Default | Behavior |
| --- | --- | --- |
| `LIVE_CALLS_ENABLED` | Off | Existing calling feature flag. Required alongside remote auditing. |
| `REMOTE_AUDIT_ENABLED` | Off | Enables remote audit endpoints, live workspace capability, and business events. |
| `REMOTE_AUDIT_WEIGHT_HZ` | `5` | Scale sampling target; bounded to 1–10 Hz. |
| `REMOTE_AUDIT_STALE_SECONDS` | `3` | Maximum reading and receive age in seconds. |
| `REMOTE_AUDIT_ACTION_SECONDS` | `45` | Command expiry in seconds, with a minimum of 10. |
| `REMOTE_AUDIT_CAPTURE_WINDOW_SECONDS` | `3` | Maximum difference between the scale timestamp and associated camera timestamp. |

A hardware stable flag governs when present. A hardware unstable flag always blocks weight capture. A configured fallback uses distinct recent readings with the same precision and mode, a bounded spread, and a minimum observation span of `(samples − 1) / (2 × weight_hz)` seconds. Use a freshness window that can fit the configured sample count at the device's genuine update rate. Live data is shared through an unlogged PostgreSQL cache with one bounded entry per call. An unclean database restart clears it. Audit artifacts and state use logged storage.

Versioned report snapshots and immutable captured files live in PostgreSQL. Include the audit tables and original LOS media in the same backup and retention policy. Evidence is served through the authenticated API. A reverse proxy should allow WebSocket connections on `/api/v1/calls/events` and multipart uploads up to the LOS evidence limit plus overhead. Existing reports remain available when calls end while the audit feature is enabled.

To stop new audit work, set `REMOTE_AUDIT_ENABLED=0` and restart LOS. Ordinary call behavior continues. Retain migration `0015` for ordinary operational rollback. Downgrading the migration removes the audit tables and their data, so use a known backup and preserve the records before any schema downgrade.

## Verification commands

From the repository root:

```bash
# Point this to a migrated, disposable PostgreSQL database.
export LOS_CALL_TEST_DATABASE_URL='postgresql://.../los_audit_test'
.venv/bin/python scripts/verify_live_calls.py
.venv/bin/python scripts/verify_remote_audits.py

# The legacy suite provisions a separate, temporary database from LOS_DATABASE_URL.
.venv/bin/python scripts/verify_release.py

npm --prefix frontend run test:calls
npm --prefix frontend run test:remote-audit
```

The optional synthetic LiveKit smoke test is documented in the [live calling deployment guide](live-calling-deployment.md). Physical scale, camera, scanner and operator acknowledgement acceptance takes place at the pilot branch.
