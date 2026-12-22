"""Receive station diagnostics and expose branch-scoped inspection records."""
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from psycopg.types.json import Jsonb
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from .auth import station, super_admin
from .db import database
from .jobs import STATION_OCCUPIED, station_assignment
from .machine_operations import lock_station

router = APIRouter(tags=["Inspection"])
STALE_AFTER = timedelta(seconds=60)
CheckType = Literal["application", "camera", "scale", "connection"]


class DiagnosticPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Checks(DiagnosticPayload):
    application: Literal["ok", "fault"]
    camera: Literal["ok", "fault", "warning", "unknown"]
    scale: Literal["ok", "waiting", "stale", "fault", "unknown"]


class DailyCaptures(DiagnosticPayload):
    day: date
    jewellery: Annotated[int, Field(strict=True, ge=0, le=1_000_000)]
    tare: Annotated[int, Field(strict=True, ge=0, le=1_000_000)]


class Sample(DiagnosticPayload):
    sampled_at: AwareDatetime
    checks: Checks
    uptime_seconds: Annotated[int, Field(strict=True, ge=0, le=3_155_760_000)] | None = None
    daily_captures: DailyCaptures | None = None


class Report(DiagnosticPayload):
    samples: Annotated[list[Sample], Field(min_length=1, max_length=100)]


class ServiceEntry(DiagnosticPayload):
    note: Annotated[str, Field(min_length=1, max_length=2000)]
    next_due_date: date | None = None


@router.get("/station/inspection")
def station_inspection(machine=Depends(station), conn=Depends(database)):
    assignment = station_assignment(conn, machine["id"])
    job = {key: assignment[key] for key in ("job_id", "operation", "status", "reset_pending")} if assignment else None
    branch = conn.execute("SELECT timezone FROM branches WHERE code = %s",
                          (machine["branch_code"],)).fetchone()
    return {"station_id": machine["id"], "branch_code": machine["branch_code"],
            "timezone": branch["timezone"], "job": job}


@router.post("/station/inspection/samples", status_code=204)
def record_samples(report: Report, machine=Depends(station), conn=Depends(database)):
    station_id = machine["id"]
    # Serialize heartbeat changes with other reports for this registration.
    if not lock_station(conn, station_id)["enabled"]:
        raise HTTPException(401, "Invalid station credentials.")
    now = datetime.now(UTC)
    if any(sample.sampled_at > now + timedelta(seconds=30) for sample in report.samples):
        raise HTTPException(422, "Sample timestamp is ahead of LOS time.")

    newest = max(sample.sampled_at for sample in report.samples)
    with conn.cursor() as cursor:
        cursor.executemany("""
            INSERT INTO station_inspection_samples
                (station_id, sampled_at, checks, uptime_seconds, daily_captures)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (station_id, sampled_at) DO NOTHING
        """, [
            (station_id, sample.sampled_at, Jsonb(sample.checks.model_dump()), sample.uptime_seconds,
             Jsonb(sample.daily_captures.model_dump(mode="json")) if sample.daily_captures else None)
            for sample in report.samples
        ])

    if newest >= now - STALE_AFTER:
        previous = conn.execute("""
            SELECT received_at FROM station_inspection_heartbeats WHERE station_id = %s
        """, (station_id,)).fetchone()
        if previous is None or now - previous["received_at"] > STALE_AFTER:
            if previous is not None:
                conn.execute("""
                    INSERT INTO station_inspection_connections VALUES (%s, %s, 'stale')
                """, (station_id, previous["received_at"] + STALE_AFTER))
            conn.execute("INSERT INTO station_inspection_connections VALUES (%s, %s, 'online')",
                         (station_id, now))
        conn.execute("""
            INSERT INTO station_inspection_heartbeats VALUES (%s, %s)
            ON CONFLICT (station_id) DO UPDATE SET received_at = EXCLUDED.received_at
        """, (station_id, now))
    conn.commit()


def visible_stations(conn, staff_id, branch_code=None, station_id=None):
    rows = conn.execute(f"""
        SELECT s.id, s.name, s.serial_number, s.enabled, s.branch_code, b.name AS branch_name, b.timezone,
            coalesce(h.received_at, s.last_seen_at) AS last_seen_at,
            h.received_at AS inspection_seen_at, sample.sampled_at, sample.checks,
            sample.uptime_seconds, sample.daily_captures,
            j.operation AS job_operation, j.status AS job_status
        FROM stations s
        JOIN branches b ON b.code = s.branch_code
        JOIN staff_branch_access sb ON sb.branch_code = s.branch_code
        LEFT JOIN station_inspection_heartbeats h ON h.station_id = s.id
        LEFT JOIN LATERAL (
            SELECT sampled_at, checks, uptime_seconds, daily_captures
            FROM station_inspection_samples WHERE station_id = s.id
            ORDER BY sampled_at DESC LIMIT 1
        ) sample ON true
        LEFT JOIN station_jobs j ON j.station_id = s.id AND {STATION_OCCUPIED}
        WHERE sb.staff_id = %s AND (%s::text IS NULL OR s.branch_code = %s)
            AND (%s::text IS NULL OR s.id = %s)
        ORDER BY s.branch_code, s.id
    """, (staff_id, branch_code, branch_code, station_id, station_id)).fetchall()
    now = datetime.now(UTC)
    for row in rows:
        seen = row.pop("last_seen_at")
        inspection_seen = row.pop("inspection_seen_at")
        row.update(
            last_seen_at=seen,
            connection="disabled" if not row["enabled"] else
                "online" if seen and now - seen <= STALE_AFTER else "stale",
            stale_since=inspection_seen + STALE_AFTER
                if row["enabled"] and inspection_seen and now - inspection_seen > STALE_AFTER else None,
        )
    return rows


def visible_station(conn, staff_id, station_id):
    rows = visible_stations(conn, staff_id, station_id=station_id)
    if not rows:
        raise HTTPException(404, "Station not found.")
    return rows[0]


@router.get("/inspection/stations")
def inspection_stations(branch_code: Annotated[str | None, Query(max_length=80)] = None,
                        actor=Depends(super_admin), conn=Depends(database)):
    return visible_stations(conn, actor["id"], branch_code=branch_code)


@router.get("/inspection/stations/{station_id}")
def inspection_detail(station_id: str, from_date: date | None = None, to_date: date | None = None,
                      check_type: CheckType | None = None, before: AwareDatetime | None = None,
                      actor=Depends(super_admin), conn=Depends(database)):
    row = visible_station(conn, actor["id"], station_id)
    if from_date and to_date and from_date > to_date:
        raise HTTPException(422, "Start date must be on or before the end date.")
    events = conn.execute("""
        WITH observations AS (
            SELECT sampled_at AS occurred_at, probe.key AS check_type, probe.value AS state,
                lag(probe.value) OVER (PARTITION BY probe.key ORDER BY sampled_at) AS previous
            FROM station_inspection_samples CROSS JOIN LATERAL jsonb_each_text(checks) AS probe
            WHERE station_id = %s
        ), changes AS (
            SELECT * FROM observations WHERE state IS DISTINCT FROM previous
                AND NOT (check_type = 'scale' AND state IN ('ok', 'waiting')
                         AND coalesce(previous, '') IN ('ok', 'waiting'))
            UNION ALL
            SELECT occurred_at, 'connection', state,
                CASE state WHEN 'stale' THEN 'online' ELSE
                    CASE WHEN row_number() OVER (ORDER BY occurred_at) > 1 THEN 'stale' END
                END
            FROM station_inspection_connections WHERE station_id = %s
            UNION
            SELECT %s::timestamptz, 'connection', 'stale', 'online' WHERE %s::timestamptz IS NOT NULL
        ), filtered AS (
            SELECT *, (occurred_at AT TIME ZONE %s)::date AS local_day FROM changes
            WHERE (%s::text IS NULL OR check_type = %s)
                AND (%s::timestamptz IS NULL OR occurred_at < %s)
        )
        SELECT occurred_at, check_type, state, previous FROM (
            SELECT * FROM filtered
            WHERE (%s::date IS NULL OR local_day >= %s) AND (%s::date IS NULL OR local_day <= %s)
            ORDER BY occurred_at DESC FETCH FIRST 104 ROWS WITH TIES
        ) page ORDER BY occurred_at DESC, check_type
    """, (station_id, station_id, row["stale_since"], row["stale_since"], row["timezone"],
          check_type, check_type, before, before, from_date, from_date, to_date, to_date)).fetchall()
    # Keep every check at the same sample timestamp on one page.
    next_before = None
    if len(events) > 100:
        boundary = events[99]["occurred_at"]
        if events[-1]["occurred_at"] < boundary:
            events = [event for event in events if event["occurred_at"] >= boundary]
            next_before = boundary
    service = conn.execute("""
        SELECT e.id, e.recorded_at, e.note, e.next_due_date, s.name AS recorded_by
        FROM station_service_entries e JOIN staff s ON s.id = e.staff_id
        WHERE e.station_id = %s ORDER BY e.id DESC
    """, (station_id,)).fetchall()
    return {"station": row, "events": events, "service": service,
            "next_before": next_before}


@router.post("/inspection/stations/{station_id}/service", status_code=201)
def add_service(station_id: str, payload: ServiceEntry, actor=Depends(super_admin), conn=Depends(database)):
    visible_station(conn, actor["id"], station_id)
    note = payload.note.strip()
    if not note:
        raise HTTPException(422, "Enter a service note.")
    entry = conn.execute("""
        INSERT INTO station_service_entries (station_id, staff_id, note, next_due_date)
        VALUES (%s, %s, %s, %s)
        RETURNING id, recorded_at, note, next_due_date
    """, (station_id, actor["id"], note, payload.next_due_date)).fetchone()
    conn.commit()
    return entry | {"recorded_by": actor["name"]}
