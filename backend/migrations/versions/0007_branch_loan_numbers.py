"""Correct the Virugambakkam branch code and allocate public loan IDs by branch and year."""
from alembic import op

revision = "0007"
down_revision = "0006"


def upgrade():
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM branches WHERE code = '1001' AND name = 'Virugambakkam Branch') THEN
                INSERT INTO branches (code, name, timezone, district_group)
                SELECT 'BM4281', 'Chennai – Virugambakkam', timezone, 'Chennai and surrounding areas'
                FROM branches WHERE code = '1001'
                ON CONFLICT (code) DO NOTHING;
                UPDATE staff_branches SET branch_code = 'BM4281' WHERE branch_code = '1001';
                UPDATE stations SET branch_code = 'BM4281' WHERE branch_code = '1001';
                UPDATE loans SET branch_code = 'BM4281' WHERE branch_code = '1001';
                DELETE FROM branches WHERE code = '1001';
            END IF;
        END $$;

        ALTER TABLE loans ADD COLUMN loan_number text UNIQUE;
        CREATE TABLE branch_loan_counters (
            branch_code text NOT NULL REFERENCES branches,
            loan_year integer NOT NULL,
            last_number integer NOT NULL CHECK (last_number BETWEEN 1 AND 999999),
            PRIMARY KEY (branch_code, loan_year)
        );
    """)


def downgrade():
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM loans WHERE loan_number IS NOT NULL) THEN
                RAISE EXCEPTION 'Downgrade would remove issued loan IDs';
            END IF;
        END $$;
        DROP TABLE branch_loan_counters;
        ALTER TABLE loans DROP COLUMN loan_number;
    """)
