"""Store verified release tare and the staff closure record."""
from alembic import op

revision = "0003"
down_revision = "0002"


def upgrade():
    op.execute("""
        CREATE TABLE release_results (
            job_id uuid PRIMARY KEY REFERENCES station_jobs,
            submission_digest text NOT NULL,
            manifest jsonb NOT NULL,
            CHECK ((manifest->>'verification_result' = 'MATCH') IS TRUE),
            CHECK ((manifest->'confirmed' = 'true'::jsonb) IS TRUE)
        );
        ALTER TABLE private_media DROP CONSTRAINT private_media_kind_check;
        ALTER TABLE private_media ADD CONSTRAINT private_media_kind_check
            CHECK (kind IN ('customer_photo','item_photo','group_photo','station_pdf','pledge_photo','release_photo'));
        CREATE UNIQUE INDEX one_release_photo ON private_media (job_id) WHERE kind = 'release_photo';
        ALTER TABLE loans ADD COLUMN closed_by bigint REFERENCES staff, ADD COLUMN closed_at timestamptz;
        ALTER TABLE loans ADD CONSTRAINT loans_closure_check CHECK (
            (closed_by IS NULL AND closed_at IS NULL) OR
            (status = 'closed' AND closed_by IS NOT NULL AND closed_at IS NOT NULL)
        );
    """)


def downgrade():
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM station_jobs WHERE operation = 'release')
                OR EXISTS (SELECT 1 FROM loans WHERE closed_at IS NOT NULL) THEN
                RAISE EXCEPTION 'Downgrade would discard loan closure workflow data';
            END IF;
        END $$;
        ALTER TABLE loans DROP CONSTRAINT loans_closure_check, DROP COLUMN closed_by, DROP COLUMN closed_at;
        DROP INDEX one_release_photo;
        ALTER TABLE private_media DROP CONSTRAINT private_media_kind_check;
        ALTER TABLE private_media ADD CONSTRAINT private_media_kind_check
            CHECK (kind IN ('customer_photo','item_photo','group_photo','station_pdf','pledge_photo'));
        DROP TABLE release_results;
    """)
