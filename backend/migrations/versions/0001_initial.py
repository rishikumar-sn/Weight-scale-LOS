"""Initial branch, staff, loan, station and evidence schema."""
from alembic import op

revision = "0001"
down_revision = None


def upgrade():
    op.execute("""
        CREATE TABLE branches (
            code text PRIMARY KEY,
            name text NOT NULL,
            timezone text NOT NULL
        );
        CREATE TABLE staff (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            username text UNIQUE NOT NULL,
            name text NOT NULL,
            password_hash text NOT NULL
        );
        CREATE TABLE staff_branches (
            staff_id bigint REFERENCES staff ON DELETE CASCADE,
            branch_code text REFERENCES branches,
            PRIMARY KEY (staff_id, branch_code)
        );
        CREATE TABLE staff_sessions (
            token_hash text PRIMARY KEY,
            staff_id bigint NOT NULL REFERENCES staff ON DELETE CASCADE,
            expires_at timestamptz NOT NULL
        );
        CREATE INDEX staff_sessions_expiry ON staff_sessions (expires_at);
        CREATE TABLE stations (
            id text PRIMARY KEY,
            branch_code text NOT NULL REFERENCES branches,
            name text NOT NULL,
            credential_hash text NOT NULL,
            enabled boolean NOT NULL DEFAULT true,
            last_seen_at timestamptz
        );
        CREATE INDEX stations_branch ON stations (branch_code);
        CREATE SEQUENCE loan_id_seq AS integer MINVALUE 10000000 MAXVALUE 99999999 NO CYCLE;
        CREATE TABLE loans (
            id integer PRIMARY KEY DEFAULT nextval('loan_id_seq'),
            branch_code text NOT NULL REFERENCES branches,
            customer_name text NOT NULL,
            declared_piece_count integer NOT NULL CHECK (declared_piece_count BETWEEN 1 AND 999),
            status text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','active','closed')),
            created_by bigint NOT NULL REFERENCES staff,
            created_at timestamptz NOT NULL DEFAULT now()
        );
        CREATE INDEX loans_branch_id ON loans (branch_code, id DESC);
        CREATE TABLE station_jobs (
            id uuid PRIMARY KEY,
            loan_id integer NOT NULL REFERENCES loans,
            station_id text NOT NULL REFERENCES stations,
            operation text NOT NULL CHECK (operation IN ('capture_jewellery','pledge','release')),
            status text NOT NULL CHECK (status IN ('queued','acknowledged','completed')),
            initiated_by bigint NOT NULL REFERENCES staff,
            created_at timestamptz NOT NULL DEFAULT now(),
            acknowledged_at timestamptz,
            completed_at timestamptz,
            UNIQUE (loan_id, operation)
        );
        CREATE UNIQUE INDEX one_active_station_job ON station_jobs (station_id)
            WHERE status IN ('queued','acknowledged');
        CREATE TABLE job_events (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            job_id uuid NOT NULL REFERENCES station_jobs,
            status text NOT NULL,
            staff_id bigint REFERENCES staff,
            station_id text REFERENCES stations,
            occurred_at timestamptz NOT NULL DEFAULT now(),
            CHECK (num_nonnulls(staff_id, station_id) = 1)
        );
        CREATE INDEX job_events_job ON job_events (job_id, id);
        CREATE TABLE jewellery_results (
            job_id uuid PRIMARY KEY REFERENCES station_jobs,
            submission_digest text NOT NULL,
            manifest jsonb NOT NULL
        );
        CREATE TABLE private_media (
            id uuid PRIMARY KEY,
            loan_id integer NOT NULL REFERENCES loans,
            job_id uuid REFERENCES station_jobs,
            kind text NOT NULL CHECK (kind IN ('customer_photo','item_photo','group_photo','station_pdf')),
            mime_type text NOT NULL,
            content bytea NOT NULL,
            CHECK ((kind = 'customer_photo') = (job_id IS NULL))
        );
        CREATE UNIQUE INDEX one_customer_photo ON private_media (loan_id) WHERE kind = 'customer_photo';
    """)


def downgrade():
    op.execute("""
        DROP TABLE private_media, jewellery_results, job_events, station_jobs, loans,
            stations, staff_sessions, staff_branches, staff, branches;
        DROP SEQUENCE loan_id_seq;
    """)
