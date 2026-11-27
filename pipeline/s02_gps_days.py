"""Step 2: process the GPS archive one day at a time (extract -> aggregate -> delete).

For each day we keep three small Parquet files in data/gps_daily/:
  trips_<day>.parquet       one row per GPS trip (route, vehicle, first/last ping, ping count)
  visits_<day>.parquet      when each trip passed each stop of its route (stop-visit table)
  ticketgps_<day>.parquet   for tickets with a vehicle number: where that bus was when the ticket was sold

Usage: python s02_gps_days.py [YYYY_MM_DD ...]   (default: all days not yet done)
"""
import subprocess
import sys
import time
from common import GPS_7Z, GPS_OUT, TMP, OUT, STOP_RADIUS_M, CELL_DEG, con

ALL_DAYS = [f"2026_10_{d:02d}" for d in range(1, 32)]


def process_day(day: str):
    fname = f"bus_movements_{day}.db"
    db = TMP / fname
    done = GPS_OUT / f"ticketgps_{day}.parquet"
    if done.exists():
        print(day, "already done"); return
    t0 = time.time()
    if not db.exists():
        subprocess.run(["7zz", "e", "-y", f"-o{TMP}", str(GPS_7Z), fname], check=True,
                       stdout=subprocess.DEVNULL)
    t1 = time.time()
    c = con()
    c.execute("SET threads=6; SET memory_limit='9GB'")
    c.execute("INSTALL sqlite; LOAD sqlite;")
    # Deduplicate, cast, and drop pings outside the Delhi NCR box.
    c.execute(f"""
    CREATE TABLE p AS
    SELECT DISTINCT vehicle_id, trip_id,
           CAST(CAST(route_id AS BIGINT) AS VARCHAR) AS route_id,
           TRY_CAST(lat AS DOUBLE) AS lat, TRY_CAST(lng AS DOUBLE) AS lon,
           speed, TRY_CAST("timestamp" AS BIGINT) AS ts
    FROM sqlite_scan('{db}', 'vehicle_feed')
    WHERE TRY_CAST(lat AS DOUBLE) BETWEEN 28.2 AND 29.0
      AND TRY_CAST(lng AS DOUBLE) BETWEEN 76.7 AND 77.7
    """)
    n_p = c.execute("SELECT count(*) FROM p").fetchone()[0]

    c.execute(f"""
    COPY (
      SELECT trip_id, any_value(route_id) route_id, any_value(vehicle_id) vehicle_id,
             count(*) n_pings, min(ts) ts_first, max(ts) ts_last,
             count(DISTINCT vehicle_id) n_veh
      FROM p GROUP BY trip_id
    ) TO '{GPS_OUT}/trips_{day}.parquet' (FORMAT parquet)""")

    # Stop visits: equi-join pings to stops of the same route in neighbouring grid cells,
    # then keep pairs within STOP_RADIUS_M.
    c.execute(f"""
    CREATE TABLE rs AS
    SELECT route_id, seq, lat AS slat, lon AS slon,
           CAST(floor(lat/{CELL_DEG}) AS INT) + dy AS cy,
           CAST(floor(lon/{CELL_DEG}) AS INT) + dx AS cx
    FROM '{OUT}/route_stops.parquet',
         (SELECT unnest([-1,0,1]) dy), (SELECT unnest([-1,0,1]) dx)
    """)
    c.execute(f"""
    COPY (
      WITH pc AS (
        SELECT *, CAST(floor(lat/{CELL_DEG}) AS INT) cy, CAST(floor(lon/{CELL_DEG}) AS INT) cx FROM p
      ), j AS (
        SELECT pc.trip_id, pc.vehicle_id, pc.route_id, rs.seq, pc.ts, pc.speed,
               111320*sqrt(power(pc.lat-rs.slat,2) + power((pc.lon-rs.slon)*cos(radians(28.6)),2)) AS d
        FROM pc JOIN rs USING (route_id, cy, cx)
      )
      SELECT trip_id, any_value(vehicle_id) vehicle_id, any_value(route_id) route_id, seq,
             min(ts) t_first, max(ts) t_last, arg_min(ts, d) t_near, min(d) d_min, count(*) n
      FROM j WHERE d < {STOP_RADIUS_M}
      GROUP BY trip_id, seq
    ) TO '{GPS_OUT}/visits_{day}.parquet' (FORMAT parquet)""")

    # Where was each ticketed bus at ticket time? ASOF join on the nearest earlier ping,
    # plus the nearest later ping to bound the gap.
    dstr = day.replace("_", "-")
    c.execute(f"""
    CREATE TABLE tk AS SELECT ticket_id, vehicle_number AS vehicle_id, ts
    FROM '{OUT}/tickets_raw.parquet' WHERE day = DATE '{dstr}' AND vehicle_number IS NOT NULL""")
    c.execute("CREATE TABLE ps AS SELECT vehicle_id, ts, lat, lon, route_id, trip_id FROM p ORDER BY vehicle_id, ts")
    c.execute(f"""
    COPY (
      SELECT tk.ticket_id, b.route_id gps_route_id, b.trip_id gps_trip_id, b.lat, b.lon,
             tk.ts - b.ts AS gap_before_s, a.ts - tk.ts AS gap_after_s,
             a.trip_id AS next_trip_id, a.lat AS next_lat, a.lon AS next_lon
      FROM tk
      ASOF LEFT JOIN ps b ON tk.vehicle_id = b.vehicle_id AND tk.ts >= b.ts
      ASOF LEFT JOIN ps a ON tk.vehicle_id = a.vehicle_id AND tk.ts <= a.ts
    ) TO '{done}' (FORMAT parquet)""")
    c.close()
    db.unlink()
    for extra in (TMP / (fname + "-shm"), TMP / (fname + "-wal")):
        extra.unlink(missing_ok=True)
    print(f"{day}: pings={n_p:,} extract={t1-t0:.0f}s process={time.time()-t1:.0f}s", flush=True)


if __name__ == "__main__":
    days = sys.argv[1:] or ALL_DAYS
    for d in days:
        try:
            process_day(d)
        except Exception as e:  # keep going; a failed day can be rerun on its own
            print(f"{d}: FAILED {e!r}", flush=True)
