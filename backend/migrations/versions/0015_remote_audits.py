"""Add remote auditing without changing the call or loan lifecycle schema."""
from alembic import op

revision = "0015"
down_revision = "0014"


def upgrade():
    op.execute("""
        ALTER TABLE stations ADD COLUMN remote_audit_version integer CHECK (remote_audit_version = 1);
        CREATE TABLE remote_audit_sessions (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            call_id uuid NOT NULL UNIQUE REFERENCES video_call_sessions,
            station_id text NOT NULL REFERENCES stations,
            auditor_id bigint NOT NULL REFERENCES staff,
            status text NOT NULL DEFAULT 'IN_PROGRESS'
                CHECK (status IN ('IN_PROGRESS','REVIEW_REQUIRED','PASSED','FAILED','INCOMPLETE')),
            started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            ended_at timestamptz,
            remarks text,
            UNIQUE (id, call_id)
        );
        CREATE TABLE remote_audit_loan_links (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            audit_id uuid NOT NULL REFERENCES remote_audit_sessions,
            loan_id bigint NOT NULL REFERENCES loans,
            identification jsonb NOT NULL,
            source jsonb NOT NULL,
            linked_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            status text NOT NULL DEFAULT 'IN_PROGRESS'
                CHECK (status IN ('IN_PROGRESS','REVIEW_REQUIRED','PASSED','FAILED','INCOMPLETE')),
            UNIQUE (audit_id, loan_id), UNIQUE (id, audit_id)
        );
        CREATE INDEX remote_audit_loan_history ON remote_audit_loan_links (loan_id, linked_at DESC);
        CREATE TABLE remote_audit_actions (
            action_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            call_id uuid NOT NULL REFERENCES video_call_sessions,
            audit_id uuid NOT NULL,
            audit_loan_id uuid,
            station_id text NOT NULL REFERENCES stations,
            reservation_generation uuid NOT NULL,
            action_type text NOT NULL,
            parameters jsonb NOT NULL,
            requested_by bigint NOT NULL REFERENCES staff,
            requested_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            expires_at timestamptz NOT NULL,
            schema_version integer NOT NULL DEFAULT 1 CHECK (schema_version = 1),
            request_id uuid NOT NULL,
            request_body jsonb NOT NULL,
            status text NOT NULL DEFAULT 'REQUESTED'
                CHECK (status IN ('REQUESTED','RECEIVED','PROCESSING','COMPLETED','FAILED','CANCELLED','EXPIRED')),
            updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            result jsonb,
            submission jsonb,
            FOREIGN KEY (audit_id, call_id) REFERENCES remote_audit_sessions (id, call_id),
            FOREIGN KEY (audit_loan_id, audit_id) REFERENCES remote_audit_loan_links (id, audit_id),
            UNIQUE (call_id, request_id)
        );
        CREATE INDEX remote_audit_pending ON remote_audit_actions (call_id, expires_at)
            WHERE status IN ('REQUESTED','RECEIVED','PROCESSING');
        CREATE INDEX remote_audit_action_order ON remote_audit_actions (call_id, requested_at);
        CREATE TABLE quick_chat_templates (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            category text NOT NULL,
            translations jsonb NOT NULL,
            enabled boolean NOT NULL DEFAULT true,
            updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
        );
        CREATE TABLE call_messages (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            call_id uuid NOT NULL REFERENCES video_call_sessions,
            sender_id bigint NOT NULL REFERENCES staff,
            request_id uuid NOT NULL,
            template_id uuid REFERENCES quick_chat_templates,
            language text NOT NULL CHECK (language IN ('en','ta','hi')),
            content text NOT NULL,
            sent_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            delivered_at timestamptz,
            acknowledged_at timestamptz,
            UNIQUE (call_id, request_id)
        );
        CREATE INDEX call_message_order ON call_messages (call_id, sent_at);
        CREATE TABLE remote_audit_evidence (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            action_id uuid NOT NULL UNIQUE REFERENCES remote_audit_actions,
            captured_at timestamptz NOT NULL,
            received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            mime_type text NOT NULL CHECK (mime_type IN ('image/jpeg','image/png')),
            sha256 text NOT NULL CHECK (length(sha256) = 64),
            metadata jsonb NOT NULL,
            content bytea NOT NULL
        );
        CREATE TABLE call_weight_evidence (
            action_id uuid PRIMARY KEY REFERENCES remote_audit_actions,
            evidence_id uuid NOT NULL UNIQUE REFERENCES remote_audit_evidence,
            reading_id uuid NOT NULL,
            reading_at timestamptz NOT NULL,
            weight_g numeric NOT NULL,
            reference_g numeric NOT NULL,
            reference_source jsonb NOT NULL,
            delta_g numeric NOT NULL,
            tolerance_g numeric NOT NULL CHECK (tolerance_g >= 0),
            stability text NOT NULL,
            verification_result text NOT NULL CHECK (verification_result IN ('MATCH','DISCREPANCY'))
        );
        CREATE TABLE remote_audit_reports (
            audit_id uuid NOT NULL REFERENCES remote_audit_sessions,
            version integer NOT NULL CHECK (version > 0),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            snapshot jsonb NOT NULL,
            PRIMARY KEY (audit_id, version)
        );
        CREATE TABLE remote_audit_weight_policies (
            target text NOT NULL CHECK (target IN ('INDIVIDUAL','COMBINED','EMPTY_PACKET','SEALED_PACKET')),
            precision integer NOT NULL CHECK (precision BETWEEN 0 AND 6),
            tolerance_g numeric NOT NULL CHECK (tolerance_g >= 0),
            fallback_samples integer NOT NULL CHECK (fallback_samples = 0 OR fallback_samples BETWEEN 3 AND 20),
            fallback_spread_g numeric NOT NULL CHECK (fallback_spread_g >= 0),
            PRIMARY KEY (target, precision)
        );
        CREATE UNLOGGED TABLE call_weight_live (
            call_id uuid PRIMARY KEY REFERENCES video_call_sessions,
            generation uuid NOT NULL,
            received_at timestamptz NOT NULL,
            samples jsonb NOT NULL CHECK (jsonb_array_length(samples) BETWEEN 1 AND 20)
        );
    """)
    from los.audit_templates import DEFAULTS
    from sqlalchemy import text
    import json

    conn = op.get_bind()
    for category, en, ta, hi in DEFAULTS:
        conn.execute(text("""
            INSERT INTO quick_chat_templates (category, translations)
            VALUES (:category, CAST(:translations AS jsonb))
        """), {"category": category, "translations": json.dumps({"en": en, "ta": ta, "hi": hi})})


def downgrade():
    op.execute("""
        DROP TABLE call_weight_live, remote_audit_weight_policies, remote_audit_reports,
            call_weight_evidence, remote_audit_evidence, call_messages, quick_chat_templates,
            remote_audit_actions, remote_audit_loan_links, remote_audit_sessions;
        ALTER TABLE stations DROP COLUMN remote_audit_version;
    """)
