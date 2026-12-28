import os
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

import psycopg
from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.staticfiles import StaticFiles

from . import administration, auth, call_media, call_runtime, calls, inspection, jobs, loans, station_videos
from . import audit_actions, audit_loans, audit_report, remote_audit
from .db import connect
from .media import MAX_IMAGE_BYTES, MAX_RESULT_BYTES, MIB

app = FastAPI(title="EMBSYS LOS", version="1.0.0", lifespan=call_runtime.lifespan)


class RequestPolicy:
    def __init__(self, app: Callable):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope["path"]
        api = path.startswith("/api/")

        async def add_headers(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Content-Type-Options"] = "nosniff"
                headers["X-Frame-Options"] = "DENY"
                headers["Referrer-Policy"] = "no-referrer"
                media_sources = ""
                if calls.enabled():
                    socket_scheme = "wss" if scope["scheme"] == "https" else "ws"
                    host = Headers(scope=scope).get("host", "")
                    socket_source = f"{socket_scheme}://{host}" if host and all(
                        char.isascii() and (char.isalnum() or char in ".:-[]") for char in host
                    ) else ""
                    media_sources = f"{socket_source} {call_media.endpoint()[1]}".strip()
                microphone = "(self)" if calls.enabled() else "()"
                headers["Permissions-Policy"] = f"camera=(self), microphone={microphone}"
                headers["Content-Security-Policy"] = (
                    "default-src 'none'; script-src 'self'; style-src 'self'; "
                    "img-src 'self' blob:; media-src 'self' blob:; "
                    f"connect-src 'self' {media_sources}; base-uri 'none'; "
                    "form-action 'self'; frame-ancestors 'none'"
                ) if path not in {"/docs", "/redoc"} else "frame-ancestors 'none'"
                if api or path.startswith("/reports/station-jobs/"):
                    headers["Cache-Control"] = "private, no-store"
            await send(message)

        if api and scope["method"] in {"POST", "PUT", "PATCH", "DELETE"}:
            headers = Headers(scope=scope)
            origin = headers.get("origin")
            if origin:
                host = headers.get("host", "")
                same_origin = (urlsplit(origin).scheme, urlsplit(origin).netloc) == (scope["scheme"], host)
                if not same_origin:
                    return await JSONResponse({"detail": "Origin is not allowed."}, 403)(scope, receive, add_headers)
            is_result = path.startswith("/api/v1/station/jobs/") and path.endswith(("/result", "/video-result"))
            content_type = headers.get("content-type", "").lower()
            limit = MAX_RESULT_BYTES if is_result else MAX_IMAGE_BYTES + MIB if "multipart/" in content_type else MIB
            length = headers.get("content-length")
            if length is None and ("multipart/" in content_type or headers.get("transfer-encoding")):
                return await JSONResponse({"detail": "Content-Length is required."}, 411)(scope, receive, add_headers)
            if length is not None and (len(length) > 10 or not length.isdecimal() or int(length) > limit):
                return await JSONResponse({"detail": "Request body too large."}, 413)(scope, receive, add_headers)
        return await self.app(scope, receive, add_headers)


app.add_middleware(RequestPolicy)


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    if request.url.path == "/api/v1/auth/login" or request.url.path.startswith("/api/v1/admin/"):
        return JSONResponse({"detail": [
            {key: error[key] for key in ("type", "loc", "msg")} for error in exc.errors()
        ]}, status_code=422)
    return await request_validation_exception_handler(request, exc)


@app.get("/api/v1/health")
def health():
    try:
        with connect() as conn:
            conn.execute("SELECT 1")
    except psycopg.Error as exc:
        raise HTTPException(503, "Database unavailable.") from exc
    return {"status": "ok", "service": "EMBSYS LOS"}


for router in (auth.router, loans.router, jobs.router, station_videos.router, inspection.router, administration.router, calls.router, remote_audit.router):
    app.include_router(router, prefix="/api/v1")


@app.get("/api/{unmatched:path}", include_in_schema=False)
def api_not_found(unmatched: str):
    raise HTTPException(404, "API endpoint not found.")


app.include_router(station_videos.browser)

app.mount("/", StaticFiles(directory=Path(os.getenv("LOS_WEB_DIR", "../frontend/dist")),
                           html=True, check_dir=False), name="web")
