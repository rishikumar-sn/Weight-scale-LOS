"""Allow staff to revoke in-progress jewellery capture requests."""
from alembic import op

revision = "0008"
down_revision = "0007"


def upgrade():
    op.execute("""
        ALTER TABLE station_jobs DROP CONSTRAINT station_jobs_status_check,
            ADD CONSTRAINT station_jobs_status_check
                CHECK (status IN ('queued','acknowledged','completed','cancelled'));
    """)


def downgrade():
    op.execute("""
        ALTER TABLE station_jobs DROP CONSTRAINT station_jobs_status_check,
            ADD CONSTRAINT station_jobs_status_check CHECK (
                status IN ('queued','acknowledged','completed') OR
                (status = 'cancelled' AND operation IN ('pledge','release'))
            );
    """)
