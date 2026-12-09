"""Store verified pledge tare evidence separately from jewellery captures."""
from alembic import op

revision = "0002"
down_revision = "0001"


def upgrade():
    op.execute("""
        CREATE TABLE pledge_results (
            job_id uuid PRIMARY KEY REFERENCES station_jobs,
            submission_digest text NOT NULL,
            manifest jsonb NOT NULL,
            CHECK ((manifest->>'verification_result' = 'MATCH') IS TRUE),
            CHECK ((manifest->'confirmed' = 'true'::jsonb) IS TRUE)
        );
        ALTER TABLE private_media DROP CONSTRAINT private_media_kind_check;
        ALTER TABLE private_media ADD CONSTRAINT private_media_kind_check
            CHECK (kind IN ('customer_photo','item_photo','group_photo','station_pdf','pledge_photo'));
        CREATE UNIQUE INDEX one_pledge_photo ON private_media (job_id) WHERE kind = 'pledge_photo';
    """)


def downgrade():
    # Restoring the previous media constraint requires preserving any pledge data first.
    op.execute("""
        DROP INDEX one_pledge_photo;
        ALTER TABLE private_media DROP CONSTRAINT private_media_kind_check;
        ALTER TABLE private_media ADD CONSTRAINT private_media_kind_check
            CHECK (kind IN ('customer_photo','item_photo','group_photo','station_pdf'));
        DROP TABLE pledge_results;
    """)
