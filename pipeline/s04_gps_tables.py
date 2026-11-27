"""Step 4: turn per-day stop-visit tables into hourly supply, travel-time and dwell tables.

For each GPS trip we take the stops it was seen at (in order, time increasing) and
interpolate the time it passed every stop in between, using distance along the route.
Per day and per (route, stop seq, hour IST) we keep:
  passes   number of buses that passed the stop          -> supply for the load model, headways
  tt_*     travel time from stop seq to seq+1 (seconds)  -> planner travel times
  dwell_*  time spent within 60 m of the stop            -> independent crowding check
Output: data/processed/gps_hourly.parquet, gps_trip_quality.parquet
"""
import glob
from common import GPS_OUT, OUT, con

c = con()
c.execute("SET threads=6; SET memory_limit='9GB'")
c.execute(f"CREATE TABLE rs AS SELECT route_id, seq, dist_m FROM '{OUT}/route_stops.parquet'")
# only days whose GPS step fully finished (ticketgps is written last)
days = sorted(f.split("ticketgps_")[1][:-8] for f in glob.glob(str(GPS_OUT / "ticketgps_*.parquet")))
parts = []
for day in days:
    out = GPS_OUT / f"hourly_{day}.parquet"
    parts.append(str(out))
    if out.exists():
        continue
    c.execute(f"""
    CREATE OR REPLACE TABLE v AS
    WITH raw AS (
      SELECT v.trip_id, v.route_id, v.seq, v.t_near, v.t_first, v.t_last, rs.dist_m
      FROM '{GPS_OUT}/visits_{day}.parquet' v JOIN rs USING (route_id, seq)
    ), mono AS (   -- keep visits whose time increases with stop order (drops loops / GPS jumps)
      SELECT *, max(t_near) OVER (PARTITION BY trip_id ORDER BY seq
                 ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS prev_max
      FROM raw
    )
    SELECT * EXCLUDE prev_max FROM mono WHERE prev_max IS NULL OR t_near > prev_max
    """)
    # Trips with too few stop visits are unreliable; keep trips seen at >= 5 stops.
    c.execute("""
    CREATE OR REPLACE TABLE good AS
    SELECT trip_id FROM v GROUP BY trip_id HAVING count(*) >= 5
    """)
    c.execute("""
    CREATE OR REPLACE TABLE pairs AS
    SELECT * FROM (
      SELECT trip_id, route_id, seq AS sa, t_near AS ta, dist_m AS da,
             lead(seq) OVER w AS sb, lead(t_near) OVER w AS tb, lead(dist_m) OVER w AS db
      FROM v WHERE trip_id IN (SELECT trip_id FROM good)
      WINDOW w AS (PARTITION BY trip_id ORDER BY seq)
    ) WHERE sb IS NOT NULL AND db > da AND tb > ta
      AND (db - da) / (tb - ta) < 25          -- < 90 km/h
    """)
    # Expand each visited pair to every segment s in [sa, sb), interpolating by distance.
    c.execute(f"""
    COPY (
      WITH seg AS (
        SELECT p.trip_id, p.route_id, r1.seq,
               p.ta + (r1.dist_m - p.da) / (p.db - p.da) * (p.tb - p.ta) AS t_at,
               (r2.dist_m - r1.dist_m) / (p.db - p.da) * (p.tb - p.ta) AS tt,
               (p.sb - p.sa) AS gap
        FROM pairs p
        JOIN rs r1 ON r1.route_id = p.route_id AND r1.seq >= p.sa AND r1.seq < p.sb
        JOIN rs r2 ON r2.route_id = p.route_id AND r2.seq = r1.seq + 1
      ), seg_h AS (
        SELECT *, hour(to_timestamp(t_at::BIGINT)) AS hour FROM seg
      ), dw AS (
        SELECT route_id, seq, hour(to_timestamp(t_near)) AS hour, t_last - t_first AS dwell
        FROM v WHERE trip_id IN (SELECT trip_id FROM good) AND seq > 0
      ), a AS (
        SELECT route_id, seq, hour,
               count(DISTINCT trip_id) AS passes,
               count(*) FILTER (WHERE gap <= 4) AS tt_n,
               median(tt) FILTER (WHERE gap <= 4) AS tt_med,
               avg(tt) FILTER (WHERE gap <= 4) AS tt_mean
        FROM seg_h GROUP BY ALL
      ), d AS (
        SELECT route_id, seq, hour, count(*) AS dwell_n, median(dwell) AS dwell_med, avg(dwell) AS dwell_mean
        FROM dw GROUP BY ALL
      )
      SELECT DATE '{day.replace('_', '-')}' AS day, *
      FROM a FULL OUTER JOIN d USING (route_id, seq, hour)
    ) TO '{out}' (FORMAT parquet)""")
    q = c.execute("SELECT count(*), sum(passes) FROM read_parquet(?)", [str(out)]).fetchone()
    print(day, "rows", q[0], "bus-passes", q[1], flush=True)

c.execute(f"COPY (SELECT * FROM read_parquet({parts})) TO '{OUT}/gps_hourly.parquet' (FORMAT parquet)")
c.execute(f"""
COPY (SELECT replace(split_part(filename, 'trips_', 2), '.parquet', '') AS day, count(*) AS trips,
             count(DISTINCT vehicle_id) AS buses, count(DISTINCT route_id) AS routes,
             median(n_pings) AS med_pings
      FROM read_parquet('{GPS_OUT}/trips_*.parquet', filename=true) GROUP BY ALL ORDER BY 1)
TO '{OUT}/gps_daily_summary.parquet' (FORMAT parquet)""")
print(c.sql(f"SELECT * FROM '{OUT}/gps_daily_summary.parquet'").df().to_string())
