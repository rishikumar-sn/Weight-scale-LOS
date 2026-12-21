#!/usr/bin/env python3
"""Pair a machine from a one-machine CSV downloaded from the LOS."""
import argparse
import csv
import json
import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

PROFILE_FIELDS = ("url", "station_id", "branch_code", "timezone", "token")
SHEET_ESCAPE = re.compile(r"^'(?=\s*[=+@-]|['\t\r\n])")


def read_profile(csv_path):
    with csv_path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        headers = reader.fieldnames or []
        if len(headers) != len(set(headers)) or not set(PROFILE_FIELDS).issubset(headers):
            raise ValueError("Use a machine CSV downloaded from LOS.")
        row = next(reader, None)
        if row is None or None in row or next(reader, None) is not None:
            raise ValueError("The machine CSV must contain exactly one complete machine row.")
        if any(not row[field] or not row[field].strip() for field in PROFILE_FIELDS):
            raise ValueError("The machine pairing details are incomplete.")
        return {field: SHEET_ESCAPE.sub("", row[field]) for field in PROFILE_FIELDS}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv", type=Path)
    parser.add_argument("--setup", type=Path, default=Path("scripts/setup_los_station.py"),
                        help="Path to the machine's existing LOS pairing script")
    args = parser.parse_args()
    setup = args.setup.resolve()
    if not setup.is_file():
        parser.error("Run inside the station app folder or supply --setup with the path to setup_los_station.py.")
    try:
        profile = read_profile(args.csv)
    except (OSError, ValueError, csv.Error) as error:
        parser.error(str(error))
    with TemporaryDirectory(prefix="los-pairing-") as directory:
        path = Path(directory) / "station.json"
        path.write_text(json.dumps(profile), encoding="utf-8")
        result = subprocess.run([sys.executable, str(setup), "--profile", str(path)],
                                cwd=setup.parent.parent, check=False)
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
