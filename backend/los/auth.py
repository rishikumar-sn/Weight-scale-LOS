import hashlib
import hmac
import os
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from .db import database

router = APIRouter(prefix="/auth", tags=["Staff authentication"])
COOKIE = "embsys_session"
SESSION_SECONDS = 12 * 60 * 60
SUPER_ADMIN_USERNAME = "super.admin"
ACTOR_FIELDS = ("id", "username", "name", "role")


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def password_hash(password, salt=None):
    salt = salt or secrets.token_hex(16)
    key = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1)
    return f"{salt}:{key.hex()}"


def verify_password(password, stored):
    return hmac.compare_digest(password_hash(password, stored.split(":")[0]), stored)


def bearer(request):
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    return token if scheme.lower() == "bearer" and 0 < len(token) <= 256 else ""


def session_token(request):
    return bearer(request) or request.cookies.get(COOKIE, "")


def staff(request: Request, conn=Depends(database)):
    token = session_token(request)
    actor = conn.execute("""
        SELECT s.id, s.username, s.name, s.role FROM staff_sessions t
        JOIN staff s ON s.id = t.staff_id
        WHERE t.token_hash = %s AND t.expires_at > now()
    """, (digest(token),)).fetchone() if token else None
    if actor is None:
        raise HTTPException(401, "Staff sign-in required.")
    return actor


def branch_admin(actor=Depends(staff)):
    if actor["role"] != "branch_admin":
        raise HTTPException(403, "Branch administrator access is required.")
    return actor


def super_admin(actor=Depends(staff)):
    if actor["role"] != "super_admin":
        raise HTTPException(403, "Super administrator access is required.")
    return actor


def station(request: Request, conn=Depends(database)):
    token = bearer(request)
    station_id = request.headers.get("X-Station-ID", "")
    row = conn.execute("""
        SELECT id, branch_code, name, credential_hash FROM stations WHERE id = %s AND enabled
    """, (station_id,)).fetchone() if token and 0 < len(station_id) <= 80 else None
    if row is None or not hmac.compare_digest(row.pop("credential_hash"), digest(token)):
        raise HTTPException(401, "Invalid station credentials.")
    return row


class Login(BaseModel):
    username: Annotated[str, Field(min_length=1, max_length=80)]
    password: Annotated[str, Field(min_length=1, max_length=256)]
    client: Literal["web", "native"] = "web"


@router.post("/login")
def login(payload: Login, request: Request, response: Response, conn=Depends(database)):
    row = conn.execute("SELECT * FROM staff WHERE username = %s FOR SHARE", (payload.username.strip(),)).fetchone()
    stored = row["password_hash"] if row else "0" * 32 + ":" + "0" * 64
    if not verify_password(payload.password, stored) or row is None:
        raise HTTPException(401, "Incorrect username or password.")
    token = secrets.token_urlsafe(32)
    expires = datetime.now(UTC) + timedelta(seconds=SESSION_SECONDS)
    previous = session_token(request)
    conn.execute("DELETE FROM staff_sessions WHERE expires_at <= now() OR token_hash = %s", (digest(previous),))
    conn.execute("INSERT INTO staff_sessions VALUES (%s, %s, %s)", (digest(token), row["id"], expires))
    conn.commit()
    actor = {key: row[key] for key in ACTOR_FIELDS}
    if payload.client == "native":
        return {"staff": actor, "access_token": token, "token_type": "bearer", "expires_at": expires}
    response.set_cookie(COOKIE, token, max_age=SESSION_SECONDS, httponly=True,
                        secure=request.url.scheme == "https" or os.getenv("LOS_SECURE_COOKIE") == "1",
                        samesite="strict")
    return {"staff": actor}


@router.get("/me")
def me(actor=Depends(staff)):
    return actor


@router.post("/logout", status_code=204)
def logout(request: Request, actor=Depends(staff), conn=Depends(database)):
    conn.execute("DELETE FROM staff_sessions WHERE token_hash = %s", (digest(session_token(request)),))
    conn.commit()
    response = Response(status_code=204)
    response.delete_cookie(COOKIE)
    return response
