"""Index packet numbers in existing and future pledge evidence."""
from alembic import op

revision = "0009"
down_revision = "0008"


def upgrade():
    op.execute("CREATE INDEX pledge_results_packet_id_idx ON pledge_results ((manifest->>'packet_id'))")


def downgrade():
    op.execute("DROP INDEX pledge_results_packet_id_idx")
