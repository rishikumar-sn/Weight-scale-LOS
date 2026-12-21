"""Allow confirmed tare results from a single recognition source."""
from alembic import op

revision = "0011"
down_revision = "0010"


def upgrade():
    for table in ("pledge_results", "release_results"):
        op.drop_constraint(f"{table}_manifest_check", table, type_="check")
        op.create_check_constraint(
            f"{table}_verification_check", table,
            "(manifest->>'verification_result' IN ('MATCH', 'BARCODE_ONLY', 'OCR_ONLY', 'QR_ONLY')) IS TRUE",
        )


def downgrade():
    for table in ("pledge_results", "release_results"):
        op.drop_constraint(f"{table}_verification_check", table, type_="check")
        op.create_check_constraint(
            f"{table}_manifest_check", table, "(manifest->>'verification_result' = 'MATCH') IS TRUE",
        )
