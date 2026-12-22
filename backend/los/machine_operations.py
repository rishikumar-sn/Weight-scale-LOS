"""Application access to the reservation shared with the station job trigger."""


def lock_station(conn, station_id):
    return conn.execute("SELECT * FROM stations WHERE id = %s FOR UPDATE", (station_id,)).fetchone()


def reservation(conn, station_id):
    return conn.execute("""
        SELECT * FROM machine_operation_reservations WHERE station_id = %s
    """, (station_id,)).fetchone()


def call_in_progress(conn, station_id):
    row = reservation(conn, station_id)
    return row is not None and row["operation_type"] == "call"
