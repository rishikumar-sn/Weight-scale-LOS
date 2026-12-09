"""Register a CSV of new devices and write private per-device pairing files."""
import argparse
import csv
import json
import re
import secrets
import shutil
from pathlib import Path
from urllib.parse import urlsplit

from .auth import digest
from .db import connect


def pairing_url(url):
    url = url.rstrip("/")
    endpoint = urlsplit(url)
    if (endpoint.scheme not in {"http", "https"} or not endpoint.hostname or endpoint.username
            or endpoint.password or endpoint.query or endpoint.fragment
            or endpoint.path not in {"", "/api/v1"} or any(char.isspace() for char in url)
            or endpoint.port == 0):
        raise ValueError("Enter the LOS server URL used by the devices.")
    return url


def register(csv_path, url, output):
    url = pairing_url(url)
    with csv_path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        if reader.fieldnames != ["station_id", "branch_code", "name"]:
            raise ValueError("CSV headers must be station_id,branch_code,name.")
        rows = []
        ids = set()
        for row in reader:
            if None in row or None in row.values():
                raise ValueError(f"Invalid CSV row {reader.line_num}.")
            station_id, branch, name = (row[key].strip() for key in reader.fieldnames)
            if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", station_id)
                    or not branch or not name or len(name) > 160):
                raise ValueError(f"Invalid station ID, branch or name in CSV row {reader.line_num}.")
            if station_id.lower() in ids:
                raise ValueError(f"Duplicate station ID {station_id}.")
            ids.add(station_id.lower())
            rows.append((station_id, branch, name))
    if not rows:
        raise ValueError("The CSV must contain at least one new station.")

    output.mkdir(mode=0o700)
    try:
        with connect() as conn:
            for station_id, branch, name in rows:
                record = conn.execute("SELECT timezone FROM branches WHERE code = %s", (branch,)).fetchone()
                if record is None:
                    raise ValueError(f"Unknown branch {branch} for {station_id}.")
                token = secrets.token_urlsafe(32)
                inserted = conn.execute("""
                    INSERT INTO stations (id, branch_code, name, credential_hash)
                    VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING id
                """, (station_id, branch, name, digest(token))).fetchone()
                if inserted is None:
                    raise ValueError(f"Station {station_id} already exists. Omit it from the CSV.")
                profile = {
                    "url": url, "station_id": station_id, "branch_code": branch,
                    "timezone": record["timezone"], "token": token,
                }
                # The directory and its files are for private provisioning on the LOS host.
                path = output / f"station-{station_id}.json"
                path.touch(mode=0o600, exist_ok=False)
                path.write_text(json.dumps(profile) + "\n", encoding="utf-8")
    except BaseException:
        shutil.rmtree(output)
        raise
    return len(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv", type=Path)
    parser.add_argument("--url", required=True, help="LOS address reachable by the devices")
    parser.add_argument("--output", required=True, type=Path, help="New directory for private pairing files")
    args = parser.parse_args()
    try:
        count = register(args.csv, args.url, args.output)
    except (ValueError, OSError) as error:
        parser.exit(1, f"{error}\n")
    print(f"Registered {count} stations. Pairing files saved to {args.output}.")


if __name__ == "__main__":
    main()
