"""Store branch-scoped station diagnostics and service history in LOS."""
from alembic import op

revision = "0005"
down_revision = "0004"


def upgrade():
    op.execute("""
        CREATE TABLE station_inspection_samples (
            station_id text NOT NULL REFERENCES stations,
            sampled_at timestamptz NOT NULL,
            checks jsonb NOT NULL,
            uptime_seconds bigint,
            daily_captures jsonb,
            PRIMARY KEY (station_id, sampled_at)
        );
        CREATE TABLE station_inspection_heartbeats (
            station_id text PRIMARY KEY REFERENCES stations,
            received_at timestamptz NOT NULL
        );
        CREATE TABLE station_inspection_connections (
            station_id text NOT NULL REFERENCES stations,
            occurred_at timestamptz NOT NULL,
            state text NOT NULL CHECK (state IN ('online', 'stale')),
            PRIMARY KEY (station_id, occurred_at)
        );
        CREATE TABLE station_service_entries (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            station_id text NOT NULL REFERENCES stations,
            staff_id bigint NOT NULL REFERENCES staff,
            recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            note text NOT NULL,
            next_due_date date,
            UNIQUE (station_id, id)
        );
    """)


def downgrade():
    op.execute("""
        DROP TABLE station_service_entries, station_inspection_connections,
            station_inspection_heartbeats, station_inspection_samples
    """)
