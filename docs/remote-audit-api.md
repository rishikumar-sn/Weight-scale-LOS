# Remote audit API

All paths below are relative to `/api/v1`. Requests and responses use JSON unless specified. Timestamps use ISO 8601 with an explicit timezone. IDs are UUIDs except for the existing station ID, public loan ID, and numeric staff ID. Error responses use `detail.code` and `detail.message` for business errors and FastAPI validation errors for schema violations.

Use an existing LOS staff session or native staff bearer token for auditor requests. Machines use the enrolled `X-Station-ID` and `Authorization: Bearer <station token>` headers. The current reservation must belong to the active call for live writes. The accepted auditor can issue commands within the assigned machine and loan permissions. Super Admin manages shared settings. Audit history, evidence, and reports enforce current branch and linked-loan visibility. Loan selection and verification leave the original loan record intact.

## Calling capability and telemetry

| Method | Path | Contract |
| --- | --- | --- |
| GET | `/calls/config` | Includes `remote_audit_enabled` and integer `weight_hz`. |
| POST | `/calls/capabilities` | Existing `media_mode` and `local_idle`, with optional `remote_audit_version: 1`. Explicitly send `null` to withdraw support. Call snapshots include the negotiated version. |
| POST | `/calls/{call_id}/telemetry` | Machine only. Send a fresh reading with the current `reservation_generation`. Returns 204. |
| GET | `/calls/{call_id}/weight/latest` | Accepted auditor or assigned station. Returns `valid`, `status`, nullable `reading`, `server_time`, `stale_seconds`, and `last_received_at` when known. |

Connected telemetry example:

```json
{
  "reservation_generation": "be00ab19-4d5c-489b-b0ab-1690ca8ad128",
  "reading_id": "b6a97807-69c3-456e-acc5-cb6acdc7ef1c",
  "reading_at": "2026-12-28T10:15:39.200+00:00",
  "connected": true,
  "weight_g": "42.550",
  "precision": 3,
  "stable": true,
  "mode": "GROSS"
}
```

`precision` is the number of scale decimal places in grams, from 0 through 6. The numeric value must fit that precision. Use `null` or omit `stable` and `mode` when the device cannot provide them. Known modes are `GROSS` and `NET`. A disconnected reading supplies `connected: false` and omits all measurement values. Send it once when changing state. Readings must arrive in capture order, with no future timestamps or timestamps outside the configured freshness window. Replaying an identical cached reading preserves its original receive time. Excessively frequent telemetry returns 429. The cache keeps at most 20 samples for each active call and clears on reconnect or termination. Inactive or stale states return no measurement. Status values are `CONNECTED`, `SCALE_DISCONNECTED`, `NO_READING`, `STALE`, and `CALL_DISCONNECTED`.

## Audit and loan selection

| Method | Path | Contract |
| --- | --- | --- |
| POST | `/calls/{call_id}/audits` | No body. Starts the call's audit or returns its existing session. |
| GET | `/calls/{call_id}/audits` | Returns session or `null`. |
| GET | `/calls/{call_id}/audit-loans/search?q=…&packet=true` | Exact, case-sensitive pledge packet lookup. With `packet=false`, uses the existing authorized loan search. Returns `matches` and, for packet lookup, `lookup_status`. |
| POST | `/calls/{call_id}/audit-loans` | Explicitly confirms an existing `loan_id`. Supply optional `scan_action_id` for scan confirmation or `packet_id` for manual packet confirmation. Omit both for authorized loan search selection. Returns the existing or new loan verification record and captured source fields. |
| GET | `/audits?loan_id=…&limit=50` | Audit history, optionally filtered by authorized public loan ID. |
| GET | `/audits/{audit_id}` | Session, call details, linked loans, actions, evidence metadata, messages, activity, and report versions. |
| POST | `/audits/{audit_id}/complete` | `request_id`, `decision`, optional `notes`. Shares the same idempotency ledger as `COMPLETE_AUDIT`. |
| POST | `/audits/{audit_id}/amendments` | Original auditor only, after completion or interruption. Send `request_id` and `notes`. Creates a new report version with an appended amendment. |
| GET | `/audits/{audit_id}/report.pdf?version=1&download=true` | Private PDF. Default is inline latest version, or a draft during a live audit. |
| GET | `/audits/{audit_id}/evidence/{evidence_id}` | Private original JPEG or PNG. |

Audit and loan statuses are `IN_PROGRESS`, `REVIEW_REQUIRED`, `PASSED`, `FAILED`, and `INCOMPLETE`. Passing a loan requires a completed verification action. Passing an audit requires every linked loan to be passed and at least one loan. Ending a call creates a partial report if its audit is open. Pending actions are cancelled and open loans become incomplete.

A scan accepts `barcode`, `printed_packet_number`, `qr_code`, integer `packet_count` and `image_quality` of `CLEAR` or `BLURRED`. The server derives one of `MATCH`, `BARCODE_ONLY`, `OCR_ONLY`, `QR_ONLY`, `IDENTIFIER_MISMATCH`, `MULTIPLE_PACKETS`, `BLURRED_IMAGE`, `NO_PACKET`, or `UNRECOGNIZED_IDENTIFIER`. A recognized identifier can return `LOAN_FOUND`, `NO_LOAN`, `MULTIPLE_HISTORICAL_MATCHES`, or `UNAUTHORIZED_BRANCH`. Unauthorized matches contain no loan identifiers. Candidate IDs never associate automatically. A separately authorized manual lookup can resolve an ambiguous scan.

## Quick chat and configuration

| Method | Path | Contract |
| --- | --- | --- |
| POST | `/calls/{call_id}/messages` | Accepted auditor sends `request_id`, `language` (`en`, `ta`, or `hi`), and exactly one of `template_id` or plain-text `content`. |
| GET | `/calls/{call_id}/messages` | Ordered messages with sender, text, language, status and sent, delivered, and acknowledged timestamps. |
| POST | `/calls/{call_id}/messages/{message_id}/ack` | Machine sends reservation generation and `status: "DELIVERED"` or `"ACKNOWLEDGED"`. Delivery precedes acknowledgement. Identical retries preserve timestamps. |
| GET | `/quick-chat-templates?all_templates=true` | Enabled templates for auditors. Super Admin can request disabled templates too. |
| POST / PUT | `/quick-chat-templates` / `/quick-chat-templates/{template_id}` | Super Admin sends `category`, `translations: {"en": "…", "ta": "…", "hi": "…"}`, and `enabled`. |
| GET | `/audit-weight-policies` | Existing policies by target and scale precision. |
| PUT | `/audit-weight-policies/{target}/{precision}` | Super Admin sends decimal `tolerance_g`, integer `fallback_samples` (0 or 3–20), and decimal `fallback_spread_g`. |

Quick chat states are `SENT`, `DELIVERED`, and `ACKNOWLEDGED`. The exact sent translation is saved with the message. Changing a template affects future messages.

## Audit commands and decisions

| Method | Path | Contract |
| --- | --- | --- |
| POST | `/calls/{call_id}/audit-actions` | Auditor sends a UUID `request_id`, `action_type`, optional `audit_loan_id`, and applicable fields from the table below. |
| GET | `/calls/{call_id}/audit-actions` | Accepted auditor recovers command history, execution state, and results. |
| GET | `/calls/{call_id}/pending-actions?reservation_generation=…` | Machine recovers unexpired pending machine commands for its active call and generation. |
| POST | `/calls/{call_id}/audit-actions/{action_id}/status` | Machine sends generation, `status` (`RECEIVED`, `PROCESSING`, or `FAILED`), and required `error` for failures. |
| POST | `/calls/{call_id}/audit-actions/{action_id}/result` | Machine sends multipart `metadata` as a JSON string and optional `image` file. |

The command envelope includes `action_id`, `call_id`, `audit_id`, nullable `audit_loan_id`, `station_id`, `reservation_generation`, `action_type`, `parameters`, `requested_by`, `requested_at`, `expires_at`, and `schema_version: 1`. Read models also include `status` and `updated_at`. The auditor view adds `result`. The station sees the parameters it needs for execution and echos the generation for every update. An equivalent pending machine command with a different request ID returns 409. The persisted lifecycle is `REQUESTED → RECEIVED → PROCESSING → COMPLETED`, with terminal alternatives `FAILED`, `CANCELLED`, and `EXPIRED`. Auditor decisions execute on LOS and transition directly from `REQUESTED` to `COMPLETED`.

| Action type | Inputs |
| --- | --- |
| `CAPTURE_EVIDENCE` | Optional loan link. |
| `SCAN_PACKET` | Session scope. Result includes recognition plus original evidence. |
| `CAPTURE_WEIGHT` | Loan link, `target` and `item_number` for `INDIVIDUAL`. Result echoes the machine command's `reading_id`, includes original evidence, and records the decimal comparison. |
| `CAPTURE_JEWELLERY_IMAGE` | Loan link, optional `item_number`. |
| `CHECK_SCALE_STATUS` | Session scope. Multipart metadata only. |
| `VERIFY_COUNT` | Loan link, observed integer `count`, optional `notes`. |
| `VERIFY_HALLMARK` | Loan link and `visual_result`. Optional `item_number`, `evidence_action_id`, and `notes`. |
| `COMPARE_JEWELLERY` | Loan link and `item_number`, `evidence_action_id` of its current comparison image, `visual_result`, and optional `notes`. |
| `OBSERVATION` / `DISCREPANCY` | `notes` and optional loan link. |
| `CONFIRM_WEIGHT` | Loan link, `evidence_action_id` of the weight action, and `visual_result` matching the outcome or `UNCERTAIN`. Optional `notes`. |
| `COMPLETE_LOAN` | Loan link, `decision`, optional `notes`. |
| `COMPLETE_AUDIT` | Session scope, `decision`, optional `notes`. |

Visual decisions are `MATCH`, `MISMATCH`, and `UNCERTAIN`. Weight targets are `INDIVIDUAL`, `COMBINED`, `EMPTY_PACKET`, and `SEALED_PACKET`. The first three use recorded original item weight, latest measured original group weight, and original pledge tare respectively. LOS has no distinct sealed packet measurement in the current loan schema, so `SEALED_PACKET` reports reference unavailable. Release tare appears as a separate recorded value. Weight comparisons use exact decimal arithmetic, with equality at the configured tolerance counted as `MATCH`. The result stores scale and capture times, original reference provenance, comparison values, and its stability assessment. Auditor confirmation is separately recorded.

Result metadata includes required `reservation_generation`, `captured_at` for an image, `recognition` for a packet scan, `reading_id` for a weight capture and optional `camera_name`, `operator_name`, `width`, `height`, and `frame_sequence`. Evidence must decode to a still JPEG or PNG, with a matching declared MIME type, at most 12 MiB and 24 million pixels. The original bytes and their SHA-256 are retained. Sending an identical completed result before expiry while the reservation is active is safe. A changed payload, stale generation, expired command, or inactive call is rejected.

## Business events and recovery

Connect to the existing authorized, server-to-client `/calls/events` WebSocket. Envelopes have `event_id`, `type`, `call_id`, `state_version`, `timestamp`, and `payload`. The existing persistent event ID scheme remains stable. Telemetry events use a stable ID derived from call, reading and freshness state. Deduplicate by `event_id`. The stream starts at the current cursor on connect. Recover after initial connection, socket interruption, or gaps with REST.

| Event types | Payload and recovery |
| --- | --- |
| `call.weight.updated` | Latest weight response. Use `weight/latest` to recover. |
| `call.message.created`, `call.message.delivered`, `call.message.acknowledged` | `message_id`. Load messages. |
| `audit.started` | `audit_id`. Load the session. |
| `audit.action.requested`, `audit.action.received`, `audit.action.processing`, `audit.action.completed`, `audit.action.failed`, `audit.action.cancelled`, `audit.action.expired` | `action_id`, `audit_id`, `action_type`, `status`. Recover actions or pending commands. |
| `audit.loan.identified` | `audit_id`, `audit_loan_id`. Reload auditor detail. |
| `audit.evidence.created` | `action_id`, `evidence_id`. Reload auditor detail. |
| `audit.completed` | `audit_id`, `status`. Reload auditor detail and versions. |
| `audit.amended` | `audit_id`, `request_id`, `version`, `notes`. Reload report versions. |

Machine sessions receive message and machine action updates. The accepted auditor receives operational events. LiveKit handles encrypted media transport according to the existing call configuration.
