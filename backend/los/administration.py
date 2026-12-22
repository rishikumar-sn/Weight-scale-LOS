import hmac
import os
import secrets
from typing import Annotated

from cryptography.fernet import InvalidToken
from fastapi import APIRouter, Depends, HTTPException, Request
from psycopg.errors import UniqueViolation
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from .auth import SUPER_ADMIN_USERNAME, digest, password_hash, super_admin
from .db import database
from .jobs import JEWELLERY, PLEDGE, RELEASE, station_assignment
from .machine_operations import call_in_progress, lock_station
from .pairing import cipher, pairing_url

router = APIRouter(prefix="/admin", tags=["Super administration"], dependencies=[Depends(super_admin)])


class Enrollment(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid", hide_input_in_errors=True)

    branch_code: Annotated[str, Field(min_length=1, max_length=32)]


class BranchAccount(Enrollment):
    username: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{2,79}$")]
    password: Annotated[SecretStr, Field(min_length=12, max_length=256)] | None = None


class Machine(Enrollment):
    station_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")]
    serial_number: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9 ./_:-]{0,119}$")]
    name: Annotated[str, Field(min_length=1, max_length=160)]
    url: Annotated[str, Field(min_length=1, max_length=512)]


class PairingUpdate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid", hide_input_in_errors=True)

    url: Annotated[str, Field(min_length=1, max_length=512)]
    token: Annotated[SecretStr, Field(min_length=1, max_length=256)] | None = None
    replace: bool = False


def validated_pairing_url(url):
    try:
        return pairing_url(url)
    except ValueError as error:
        raise HTTPException(422, "Enter the HTTP or HTTPS LOS address reachable by the machine.") from error


def pairing_cipher():
    try:
        return cipher()
    except ValueError as error:
        raise HTTPException(503, str(error)) from error


def pairing_record(row, url, token):
    return {key: row[key] for key in ("station_id", "branch_code", "timezone", "serial_number", "name")} | {
        "url": url, "token": token,
    }


def machine_pairing_row(conn, station_id, *, lock=False):
    lock_clause = "FOR UPDATE OF s" if lock else ""
    row = conn.execute(f"""
        SELECT s.id AS station_id, s.branch_code, b.timezone, s.serial_number, s.name,
            s.credential_hash, s.pairing_url, s.pairing_token
        FROM stations s JOIN branches b ON b.code = s.branch_code
        WHERE s.id = %s {lock_clause}
    """, (station_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Station not found.")
    return row


def selected_branch(conn, code):
    branch = conn.execute("""
        SELECT code, name, timezone FROM branches WHERE code = %s FOR KEY SHARE
    """, (code,)).fetchone()
    if branch is None:
        raise HTTPException(404, "Branch not found.")
    return branch


@router.get("/branch-accounts")
def branch_accounts(conn=Depends(database)):
    return conn.execute("""
        SELECT sb.branch_code, s.username FROM staff s JOIN staff_branches sb ON sb.staff_id = s.id
        WHERE s.role = 'branch_admin' ORDER BY s.username
    """).fetchall()


@router.post("/branch-accounts", status_code=201)
def create_branch_account(payload: BranchAccount, conn=Depends(database)):
    branch = selected_branch(conn, payload.branch_code)
    username = payload.username.lower()
    if username == SUPER_ADMIN_USERNAME:
        raise HTTPException(409, "This username is reserved.")
    password = payload.password.get_secret_value() if payload.password else "Los-" + secrets.token_urlsafe(21)
    if not password.isprintable() or not password[0].isalnum():
        raise HTTPException(422, "Start the password with a letter or number and use printable characters.")
    if conn.execute("SELECT 1 FROM staff WHERE lower(username) = %s", (username,)).fetchone():
        raise HTTPException(409, "This username is already in use.")
    account = conn.execute("""
        INSERT INTO staff (username, name, password_hash) VALUES (%s, %s, %s)
        ON CONFLICT (username) DO NOTHING RETURNING id
    """, (username, branch["name"] + " administrator", password_hash(password))).fetchone()
    if account is None:
        raise HTTPException(409, "This username is already in use.")
    conn.execute("INSERT INTO staff_branches (staff_id, branch_code) VALUES (%s, %s)",
                 (account["id"], branch["code"]))
    conn.commit()
    return {"branch_code": branch["code"], "branch_name": branch["name"], "username": username, "password": password}


@router.post("/machines", status_code=201)
def create_machine(payload: Machine, conn=Depends(database)):
    branch = selected_branch(conn, payload.branch_code)
    url = validated_pairing_url(payload.url)
    if not payload.name.isprintable():
        raise HTTPException(422, "Enter a printable machine name.")
    token = "sta_" + secrets.token_urlsafe(32)
    sealed_token = pairing_cipher().encrypt(token.encode())
    try:
        conn.execute("""
            INSERT INTO stations (id, branch_code, serial_number, name, credential_hash, pairing_url, pairing_token)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
        """, (payload.station_id, branch["code"], payload.serial_number, payload.name, digest(token), url, sealed_token))
    except UniqueViolation as error:
        message = "This serial number is already registered." if error.diag.constraint_name == "stations_serial_unique" \
            else "This station ID is already registered."
        raise HTTPException(409, message) from error
    conn.commit()
    return pairing_record(payload.model_dump() | {"timezone": branch["timezone"]}, url, token)


@router.get("/machines/{station_id}/pairing")
def get_machine_pairing(station_id: str, request: Request, conn=Depends(database)):
    row = machine_pairing_row(conn, station_id)
    token = ""
    if row["pairing_token"] is not None:
        try:
            token = pairing_cipher().decrypt(row["pairing_token"]).decode()
        except InvalidToken:
            pass
    elif station_id == os.getenv("LOS_STATION_ID"):
        token = os.getenv("LOS_STATION_TOKEN", "")
    if not token or not hmac.compare_digest(row["credential_hash"], digest(token)):
        raise HTTPException(409, "Pairing details are unavailable. Save the existing token or issue a replacement.")
    return pairing_record(row, row["pairing_url"] or str(request.base_url).rstrip("/"), token)


@router.put("/machines/{station_id}/pairing")
def save_machine_pairing(station_id: str, payload: PairingUpdate, conn=Depends(database)):
    if payload.replace == (payload.token is not None):
        raise HTTPException(422, "Provide the existing token or request a replacement.")
    url = validated_pairing_url(payload.url)
    row = machine_pairing_row(conn, station_id, lock=True)
    token = "sta_" + secrets.token_urlsafe(32) if payload.replace else payload.token.get_secret_value()
    token_hash = digest(token)
    if not payload.replace and not hmac.compare_digest(row["credential_hash"], token_hash):
        raise HTTPException(422, "The token does not match this station.")
    conn.execute("""
        UPDATE stations SET credential_hash = %s, pairing_url = %s, pairing_token = %s WHERE id = %s
    """, (token_hash, url, pairing_cipher().encrypt(token.encode()), station_id))
    conn.commit()
    return pairing_record(row, url, token)


@router.patch("/machines/{station_id}/branch")
def move_machine(station_id: str, payload: Enrollment, conn=Depends(database)):
    machine = lock_station(conn, station_id)
    if machine is None:
        raise HTTPException(404, "Station not found.")
    branch = selected_branch(conn, payload.branch_code)
    if machine["branch_code"] != branch["code"]:
        if call_in_progress(conn, station_id):
            raise HTTPException(409, "The station is reserved for a video call or awaiting call cleanup.")
        if station_assignment(conn, station_id):
            raise HTTPException(409, "Finish or cancel the current capture and clear any station reset before moving it.")
        dependent_loan = conn.execute("""
            SELECT coalesce(l.loan_number, l.id::text) AS loan_id
            FROM station_jobs j JOIN loans l ON l.id = j.loan_id
            WHERE j.station_id = %s AND j.status = 'completed' AND (
                (l.status = 'draft' AND j.operation = %s)
                OR (l.status = 'active' AND j.operation = %s AND NOT EXISTS (
                    SELECT 1 FROM station_jobs r
                    WHERE r.loan_id = l.id AND r.operation = %s AND r.status = 'completed'
                ))
            )
            LIMIT 1
        """, (station_id, JEWELLERY, PLEDGE, RELEASE)).fetchone()
        if dependent_loan:
            raise HTTPException(409, f"Loan {dependent_loan['loan_id']} still needs tare capture on this station.")
        conn.execute("UPDATE stations SET branch_code = %s WHERE id = %s", (branch["code"], station_id))
    conn.commit()
    return {"station_id": station_id, "branch_code": branch["code"], "branch_name": branch["name"]}
