"""Retain cancelled tare attempts and track station reset confirmation."""
from alembic import op

revision = "0004"
down_revision = "0003"


def upgrade():
    op.execute("""
        ALTER TABLE station_jobs DROP CONSTRAINT station_jobs_status_check,
            DROP CONSTRAINT station_jobs_loan_id_operation_key,
            ADD COLUMN cancelled_at timestamptz,
            ADD COLUMN station_reset_at timestamptz,
            ADD CONSTRAINT station_jobs_status_check CHECK (
                status IN ('queued','acknowledged','completed') OR
                (status = 'cancelled' AND operation IN ('pledge','release'))
            );
        CREATE UNIQUE INDEX one_valid_loan_operation ON station_jobs (loan_id, operation)
            WHERE status <> 'cancelled';
        CREATE INDEX loan_job_attempts ON station_jobs (loan_id, operation, created_at DESC);
        DROP INDEX one_active_station_job;
        CREATE UNIQUE INDEX one_active_station_job ON station_jobs (station_id)
            WHERE status IN ('queued','acknowledged') OR
                (status = 'cancelled' AND acknowledged_at IS NOT NULL AND station_reset_at IS NULL);
    """)


def downgrade():
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM station_jobs WHERE status = 'cancelled') THEN
                RAISE EXCEPTION 'Downgrade would discard tare cancellation history';
            END IF;
        END $$;
        DROP INDEX loan_job_attempts;
        DROP INDEX one_valid_loan_operation;
        DROP INDEX one_active_station_job;
        CREATE UNIQUE INDEX one_active_station_job ON station_jobs (station_id)
            WHERE status IN ('queued','acknowledged');
        ALTER TABLE station_jobs DROP CONSTRAINT station_jobs_status_check,
            DROP COLUMN cancelled_at, DROP COLUMN station_reset_at,
            ADD CONSTRAINT station_jobs_status_check CHECK (status IN ('queued','acknowledged','completed')),
            ADD UNIQUE (loan_id, operation);
    """)
