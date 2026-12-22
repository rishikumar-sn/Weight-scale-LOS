"""Persist live calls and share machine reservations with capture jobs."""
from alembic import op

revision = "0014"
down_revision = "0013"


def upgrade():
    op.execute("""
        ALTER TABLE stations ADD COLUMN call_media_mode text
            CHECK (call_media_mode IN ('backend_camera', 'browser_camera')),
            ADD COLUMN call_seen_at timestamptz, ADD COLUMN call_local_idle boolean NOT NULL DEFAULT false;

        CREATE TABLE machine_operation_reservations (
            station_id text PRIMARY KEY REFERENCES stations,
            operation_type text NOT NULL CHECK (operation_type IN ('capture','call')),
            operation_id uuid NOT NULL UNIQUE,
            generation uuid NOT NULL DEFAULT gen_random_uuid(),
            reserved_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            last_confirmed_at timestamptz,
            status text NOT NULL,
            CHECK ((operation_type = 'capture' AND status IN ('CAPTURE_RESERVED','CAPTURE_ACTIVE'))
                OR (operation_type = 'call' AND status IN
                    ('CALL_RESERVED','CALL_ACTIVE','CALL_RECONNECTING','RECOVERY_REQUIRED'))
                OR (operation_type = 'capture' AND status = 'RECOVERY_REQUIRED'))
        );
        INSERT INTO machine_operation_reservations (station_id, operation_type, operation_id, status)
            SELECT station_id, 'capture', id, CASE status WHEN 'queued' THEN 'CAPTURE_RESERVED'
                WHEN 'acknowledged' THEN 'CAPTURE_ACTIVE' ELSE 'RECOVERY_REQUIRED' END
            FROM station_jobs WHERE status IN ('queued','acknowledged')
                OR (status = 'cancelled' AND acknowledged_at IS NOT NULL AND station_reset_at IS NULL);

        CREATE FUNCTION sync_capture_reservation() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.status IN ('queued','acknowledged')
                OR (NEW.status = 'cancelled' AND NEW.acknowledged_at IS NOT NULL AND NEW.station_reset_at IS NULL)
            THEN
                INSERT INTO machine_operation_reservations (station_id, operation_type, operation_id, status)
                VALUES (NEW.station_id, 'capture', NEW.id,
                    CASE NEW.status WHEN 'queued' THEN 'CAPTURE_RESERVED'
                    WHEN 'acknowledged' THEN 'CAPTURE_ACTIVE' ELSE 'RECOVERY_REQUIRED' END)
                ON CONFLICT (station_id) DO UPDATE SET status = EXCLUDED.status,
                    last_confirmed_at = clock_timestamp()
                    WHERE machine_operation_reservations.operation_id = EXCLUDED.operation_id
                        AND machine_operation_reservations.operation_type = 'capture';
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Machine is reserved' USING ERRCODE = '23505',
                        CONSTRAINT = 'machine_operation_reservations_pkey';
                END IF;
            ELSE
                DELETE FROM machine_operation_reservations
                WHERE station_id = NEW.station_id AND operation_type = 'capture' AND operation_id = NEW.id;
            END IF;
            RETURN NEW;
        END $$;
        CREATE TRIGGER capture_reservation AFTER INSERT OR UPDATE OF status, station_reset_at ON station_jobs
            FOR EACH ROW EXECUTE FUNCTION sync_capture_reservation();

        CREATE TABLE video_call_sessions (
            id uuid PRIMARY KEY,
            station_id text NOT NULL REFERENCES stations,
            branch_id text NOT NULL REFERENCES branches,
            initiator_type text NOT NULL CHECK (initiator_type IN ('station','los_user')),
            initiator_id text NOT NULL,
            target_type text NOT NULL CHECK (target_type IN ('station','branch_admin','super_admin')),
            target_id text,
            accepted_user_id bigint REFERENCES staff,
            media_mode text NOT NULL CHECK (media_mode IN ('backend_camera','browser_camera')),
            livekit_room_name text NOT NULL UNIQUE,
            status text NOT NULL CHECK (status IN ('RINGING','CONNECTING','ACTIVE','RECONNECTING','ENDING',
                'COMPLETED','DECLINED','CANCELLED','MISSED','FAILED')),
            state_version integer NOT NULL DEFAULT 1 CHECK (state_version > 0),
            end_reason text,
            requested_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            expires_at timestamptz NOT NULL,
            accepted_at timestamptz,
            connected_at timestamptz,
            ended_at timestamptz,
            updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            deadline_at timestamptz,
            local_ready_at timestamptz,
            cleanup_at timestamptz,
            room_requested boolean NOT NULL DEFAULT false,
            room_ready_at timestamptz,
            room_deleted_at timestamptz,
            room_closed_at timestamptz,
            token_until timestamptz
        );
        CREATE UNIQUE INDEX video_call_one_accepted_admin ON video_call_sessions (accepted_user_id)
            WHERE status IN ('CONNECTING','ACTIVE','RECONNECTING','ENDING');
        CREATE INDEX video_call_station_history ON video_call_sessions (station_id, requested_at DESC);
        CREATE INDEX video_call_initiator_history ON video_call_sessions (initiator_type, initiator_id, requested_at DESC);
        CREATE INDEX video_call_branch_history ON video_call_sessions (branch_id, requested_at DESC);
        CREATE INDEX video_call_reconcile ON video_call_sessions (updated_at)
            WHERE ended_at IS NULL OR (room_requested AND room_closed_at IS NULL);
        CREATE TABLE video_call_events (
            event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            call_id uuid NOT NULL REFERENCES video_call_sessions,
            event_type text NOT NULL,
            actor_type text NOT NULL,
            actor_id text,
            timestamp timestamptz NOT NULL DEFAULT clock_timestamp(),
            state_version integer NOT NULL,
            metadata jsonb NOT NULL DEFAULT '{}'
        );
        CREATE TABLE video_call_notifications (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            call_id uuid NOT NULL REFERENCES video_call_sessions,
            recipient_user_id bigint NOT NULL REFERENCES staff,
            notification_type text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            read_at timestamptz,
            dismissed_at timestamptz,
            UNIQUE (call_id, recipient_user_id, notification_type)
        );
        CREATE INDEX video_call_notifications_recipient ON video_call_notifications
            (recipient_user_id, created_at DESC);
        CREATE TABLE video_call_requests (
            actor_type text NOT NULL,
            actor_id text NOT NULL,
            request_id uuid NOT NULL,
            action text NOT NULL,
            signature text NOT NULL,
            call_id uuid NOT NULL REFERENCES video_call_sessions,
            PRIMARY KEY (actor_type, actor_id, request_id)
        );
        CREATE TABLE video_call_media_status (
            call_id uuid NOT NULL REFERENCES video_call_sessions,
            role text NOT NULL CHECK (role IN ('los_ui','station_ui','station_camera')),
            connection_state text NOT NULL,
            video_ready boolean NOT NULL,
            audio_ready boolean NOT NULL,
            audio_track_sid text,
            video_track_sid text,
            confirmed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (call_id, role)
        );
    """)


def downgrade():
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM machine_operation_reservations WHERE operation_type = 'call')
                OR EXISTS (SELECT 1 FROM video_call_sessions WHERE room_requested AND room_closed_at IS NULL)
            THEN RAISE EXCEPTION 'Drain calls and complete machine cleanup before downgrade';
            END IF;
        END $$;
        DROP TRIGGER capture_reservation ON station_jobs;
        DROP FUNCTION sync_capture_reservation();
        DROP TABLE video_call_media_status, video_call_requests, video_call_notifications,
            video_call_events, video_call_sessions, machine_operation_reservations;
        ALTER TABLE stations DROP COLUMN call_media_mode, DROP COLUMN call_seen_at, DROP COLUMN call_local_idle;
    """)
