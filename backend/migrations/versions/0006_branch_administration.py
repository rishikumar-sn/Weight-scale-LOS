"""Add role-aware branch access, directory groups and machine serial numbers."""
from alembic import op

revision = "0006"
down_revision = "0005"


def upgrade():
    op.execute("""
        ALTER TABLE staff ADD COLUMN role text NOT NULL DEFAULT 'branch_admin'
            CHECK (role IN ('branch_admin', 'super_admin'));
        ALTER TABLE staff_branches ADD CONSTRAINT staff_one_branch UNIQUE (staff_id);
        ALTER TABLE branches ADD COLUMN district_group text;
        ALTER TABLE stations ADD COLUMN serial_number text;
        CREATE UNIQUE INDEX stations_serial_unique ON stations (lower(serial_number))
            WHERE serial_number IS NOT NULL;
        CREATE UNIQUE INDEX stations_id_case_unique ON stations (lower(id));
        CREATE VIEW staff_branch_access AS
            SELECT sb.staff_id, sb.branch_code FROM staff_branches sb
            JOIN staff s ON s.id = sb.staff_id WHERE s.role = 'branch_admin'
            UNION ALL
            SELECT s.id, b.code FROM staff s CROSS JOIN branches b WHERE s.role = 'super_admin';
    """)


def downgrade():
    op.execute("""
        DROP VIEW staff_branch_access;
        DROP INDEX stations_id_case_unique, stations_serial_unique;
        ALTER TABLE stations DROP COLUMN serial_number;
        ALTER TABLE branches DROP COLUMN district_group;
        ALTER TABLE staff_branches DROP CONSTRAINT staff_one_branch;
        ALTER TABLE staff DROP COLUMN role;
    """)
