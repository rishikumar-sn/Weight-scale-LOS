#!/usr/bin/env python3
"""Create private, unique demo credentials on first setup."""
import os
import secrets
from pathlib import Path

root = Path(__file__).resolve().parent.parent
database_password = secrets.token_urlsafe(32)
env = {
    "LOS_DATABASE_URL": f"postgresql://los:{database_password}@127.0.0.1:55432/embsys_los",
    "LOS_DB_PASSWORD": database_password,
    "LOS_SUPER_ADMIN_PASSWORD": "",
    "LOS_STAFF_USERNAME": "demo.operator",
    "LOS_STAFF_NAME": "Demo Operator",
    "LOS_STAFF_PASSWORD": secrets.token_urlsafe(24),
    "LOS_BRANCH_CODE": "BM4281",
    "LOS_BRANCH_NAME": "Chennai – Virugambakkam",
    "LOS_BRANCH_TIMEZONE": "Asia/Kolkata",
    "LOS_STATION_ID": "EI-A-001",
    "LOS_STATION_NAME": "Jewellery Station",
    "LOS_STATION_TOKEN": secrets.token_urlsafe(32),
    "LOS_PORT": "8080",
}
try:
    fd = os.open(root / ".env", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
except FileExistsError:
    print("Using the existing .env.")
else:
    with os.fdopen(fd, "w") as file:
        for key, value in env.items():
            file.write(f"{key}={value!r}\n")
    print("Created private demo credentials in .env.")
