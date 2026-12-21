"""Store cumulative loan recordings alongside their station report revisions."""
from alembic import op

revision = "0013"
down_revision = "0012"


def upgrade():
    op.execute("""
        CREATE TABLE loan_capture_videos (
            job_id uuid NOT NULL,
            report_revision integer NOT NULL CHECK (report_revision >= 2),
            media_id uuid NOT NULL UNIQUE REFERENCES private_media,
            capture_ids text[] NOT NULL CHECK (cardinality(capture_ids) > 0),
            size_bytes integer NOT NULL CHECK (size_bytes > 0 AND size_bytes < 200000),
            PRIMARY KEY (job_id, report_revision),
            FOREIGN KEY (job_id, report_revision) REFERENCES station_report_revisions
        );
    """)


def downgrade():
    op.execute("""
        CREATE TEMP TABLE cumulative_evidence ON COMMIT DROP AS
            SELECT v.job_id, v.report_revision, v.media_id AS video_id, r.media_id AS pdf_id
            FROM loan_capture_videos v JOIN station_report_revisions r USING (job_id, report_revision);
        DROP TABLE loan_capture_videos;
        DELETE FROM station_report_revisions r USING cumulative_evidence e
            WHERE r.job_id = e.job_id AND r.report_revision = e.report_revision;
        DELETE FROM private_media m USING cumulative_evidence e
            WHERE m.id IN (e.video_id, e.pdf_id);
    """)
