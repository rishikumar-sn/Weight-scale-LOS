"""Store station pairing profiles for administrator retrieval."""
from alembic import op

revision = "0010"
down_revision = "0009"


def upgrade():
    op.execute("""
        ALTER TABLE stations
            ADD COLUMN pairing_url text,
            ADD COLUMN pairing_token bytea
    """)


def downgrade():
    op.execute("ALTER TABLE stations DROP COLUMN pairing_url, DROP COLUMN pairing_token")
