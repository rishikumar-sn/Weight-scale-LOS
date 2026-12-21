"""Store capture recordings and immutable station report revisions."""
from alembic import op

revision = "0012"
down_revision = "0011"


def upgrade():
    op.execute("""
        ALTER TABLE private_media DROP CONSTRAINT private_media_kind_check;
        ALTER TABLE private_media ADD CONSTRAINT private_media_kind_check
            CHECK (kind IN ('customer_photo','item_photo','group_photo','station_pdf',
                            'pledge_photo','release_photo','station_video'));
        CREATE TABLE station_videos (
            job_id uuid NOT NULL REFERENCES station_jobs,
            loan_id integer NOT NULL REFERENCES loans,
            capture_id text NOT NULL,
            photo_field text NOT NULL,
            video_field text NOT NULL,
            photo_media_id uuid NOT NULL REFERENCES private_media,
            media_id uuid NOT NULL UNIQUE REFERENCES private_media,
            format text NOT NULL CHECK (format IN ('webm','avi')),
            size_bytes integer NOT NULL CHECK (size_bytes > 0 AND
                ((format = 'webm' AND size_bytes < 200000) OR (format = 'avi' AND size_bytes < 500000))),
            content_digest text NOT NULL,
            uploaded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (job_id, video_field),
            UNIQUE (job_id, capture_id),
            UNIQUE (job_id, photo_media_id)
        );
        CREATE INDEX station_videos_loan ON station_videos (loan_id);
        CREATE TABLE station_report_revisions (
            job_id uuid NOT NULL REFERENCES station_jobs,
            loan_id integer NOT NULL REFERENCES loans,
            report_revision integer NOT NULL CHECK (report_revision >= 1),
            report_stage text NOT NULL CHECK (report_stage IN ('jewellery','pledge','release')),
            media_id uuid NOT NULL UNIQUE REFERENCES private_media,
            report_video_refs jsonb NOT NULL CHECK (jsonb_typeof(report_video_refs) = 'array'),
            submission_digest text NOT NULL,
            uploaded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (job_id, report_revision)
        );
        CREATE INDEX station_report_revisions_loan ON station_report_revisions (loan_id);
    """)
    for operation, stage, table in (("capture_jewellery", "jewellery", "jewellery_results"),
                                      ("pledge", "pledge", "pledge_results"),
                                      ("release", "release", "release_results")):
        op.execute(f"""
            INSERT INTO station_report_revisions
                (job_id, loan_id, report_revision, report_stage, media_id,
                 report_video_refs, submission_digest, uploaded_at)
            SELECT j.id, j.loan_id, 1, '{stage}', m.id, '[]'::jsonb,
                   r.submission_digest, coalesce(j.completed_at, j.created_at)
            FROM {table} r JOIN station_jobs j ON j.id = r.job_id
            JOIN private_media m ON m.job_id = j.id AND m.kind = 'station_pdf'
                AND '/api/v1/media/' || m.id::text = r.manifest->>'station_pdf_url'
            WHERE j.operation = '{operation}' AND j.status = 'completed'
        """)


def downgrade():
    op.execute("""
        CREATE TEMP TABLE delayed_report_media ON COMMIT DROP AS
            SELECT media_id FROM station_report_revisions WHERE report_revision > 1;
        DROP TABLE station_videos, station_report_revisions;
        DELETE FROM private_media WHERE kind = 'station_video'
            OR id IN (SELECT media_id FROM delayed_report_media);
        ALTER TABLE private_media DROP CONSTRAINT private_media_kind_check;
        ALTER TABLE private_media ADD CONSTRAINT private_media_kind_check
            CHECK (kind IN ('customer_photo','item_photo','group_photo','station_pdf','pledge_photo','release_photo'));
    """)
