import csv
import os
from pathlib import Path
from zoneinfo import ZoneInfo

from .auth import SUPER_ADMIN_USERNAME, digest, password_hash, verify_password
from .db import connect


def seed_super_admin(conn, password):
    row = conn.execute("SELECT id, role, password_hash FROM staff WHERE username = %s FOR UPDATE",
                       (SUPER_ADMIN_USERNAME,)).fetchone()
    if row and row["role"] != "super_admin":
        raise ValueError("super.admin is reserved for the super administrator.")
    if not password:
        if row:
            # Disable sign-in and revoke any active sessions when the setting is cleared.
            conn.execute("UPDATE staff SET password_hash = %s WHERE id = %s",
                         (password_hash(""), row["id"]))
    elif row is None:
        conn.execute("""
            INSERT INTO staff (username, name, password_hash, role)
            VALUES (%s, 'Super administrator', %s, 'super_admin')
        """, (SUPER_ADMIN_USERNAME, password_hash(password)))
    elif verify_password(password, row["password_hash"]):
        return
    else:
        conn.execute("UPDATE staff SET password_hash = %s WHERE id = %s", (password_hash(password), row["id"]))
    if row:
        conn.execute("DELETE FROM staff_sessions WHERE staff_id = %s", (row["id"],))


def seed():
    code = os.environ["LOS_BRANCH_CODE"]
    branch_name = os.environ["LOS_BRANCH_NAME"]
    if code == "1001" and branch_name == "Virugambakkam Branch":
        code, branch_name = "BM4281", "Chennai – Virugambakkam"
    timezone = os.environ["LOS_BRANCH_TIMEZONE"]
    ZoneInfo(timezone)
    username = os.environ["LOS_STAFF_USERNAME"]
    staff_password = os.environ["LOS_STAFF_PASSWORD"]
    station_token = os.environ["LOS_STATION_TOKEN"]
    super_password = os.getenv("LOS_SUPER_ADMIN_PASSWORD", "")
    if username.strip().lower() == SUPER_ADMIN_USERNAME:
        raise ValueError("super.admin is reserved for the super administrator.")
    if not 8 <= len(staff_password) <= 256:
        raise ValueError("The demo staff password must contain 8 to 256 characters.")
    if super_password and (not 8 <= len(super_password) <= 256 or not super_password.strip()):
        raise ValueError("LOS_SUPER_ADMIN_PASSWORD must contain 8 to 256 characters.")
    if len(station_token) < 32:
        raise ValueError("Generate a station token of at least 32 characters.")
    with connect() as conn:
        with Path(__file__).with_name("tamil_nadu_branches.csv").open(encoding="utf-8", newline="") as source:
            with conn.cursor() as cursor:
                cursor.executemany("""
                    INSERT INTO branches (code, name, timezone, district_group)
                    VALUES (%(code)s, %(name)s, 'Asia/Kolkata', %(district_group)s)
                    ON CONFLICT (code) DO UPDATE SET district_group = excluded.district_group
                    WHERE branches.district_group IS NULL
                """, csv.DictReader(source))
        conn.execute("""
            INSERT INTO branches (code, name, timezone) VALUES (%s, %s, %s)
            ON CONFLICT (code) DO UPDATE SET
                name = CASE WHEN branches.district_group IS NULL THEN excluded.name ELSE branches.name END,
                timezone = excluded.timezone
        """, (code, branch_name, timezone))
        seed_super_admin(conn, super_password)
        staff = conn.execute("""
            INSERT INTO staff (username, name, password_hash) VALUES (%s, %s, %s)
            ON CONFLICT (username) DO UPDATE SET name = excluded.name,
                password_hash = excluded.password_hash WHERE staff.role = 'branch_admin' RETURNING id
        """, (username, os.environ["LOS_STAFF_NAME"], password_hash(staff_password))).fetchone()
        assigned = conn.execute("""
            INSERT INTO staff_branches (staff_id, branch_code) VALUES (%s, %s)
            ON CONFLICT (staff_id) DO UPDATE SET branch_code = excluded.branch_code
            WHERE staff_branches.branch_code = excluded.branch_code RETURNING staff_id
        """, (staff["id"], code)).fetchone()
        if assigned is None:
            raise ValueError("Existing staff account belongs to another branch. Use a new username.")
        current = conn.execute("SELECT branch_code FROM stations WHERE id = %s", (os.environ["LOS_STATION_ID"],)).fetchone()
        if current and current["branch_code"] != code:
            raise ValueError("Existing station belongs to another branch. Use a new station ID for a new branch.")
        conn.execute("""
            INSERT INTO stations (id, branch_code, name, credential_hash) VALUES (%s, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET name = excluded.name, credential_hash = excluded.credential_hash
        """, (os.environ["LOS_STATION_ID"], code, os.environ["LOS_STATION_NAME"], digest(station_token)))


if __name__ == "__main__":
    seed()
