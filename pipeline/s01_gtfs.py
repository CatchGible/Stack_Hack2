"""Step 1: turn static GTFS into the tables the rest of the pipeline uses.

Outputs (data/processed/):
  routes.parquet        one row per directional route (DTC/DIMTS routes are already split UP/DOWN)
  route_stops.parquet   canonical ordered stop list per route + scheduled offset + distance along route
  route_segments.parquet road geometry between consecutive stops (cut from shapes.txt)
  sched_supply.parquet  scheduled departures per route per hour (fallback when GPS is missing)
  stops.parquet         all stops
"""
import json
import numpy as np
import pandas as pd
from common import GTFS_DIR, OUT, con

c = con()
for f in ["routes", "trips", "stop_times", "stops", "shapes"]:
    c.execute(f"CREATE VIEW {f} AS SELECT * FROM read_csv('{GTFS_DIR}/{f}.txt', all_varchar=true)")

def secs(col):
    return (f"(split_part({col},':',1)::INT*3600 + split_part({col},':',2)::INT*60 "
            f"+ split_part({col},':',3)::INT)")

c.execute(f"""
CREATE TABLE st AS
SELECT trip_id, stop_id, stop_sequence::INT seq, {secs('arrival_time')} arr
FROM stop_times
""")
c.execute("""
CREATE TABLE trip_pat AS
SELECT t.route_id, t.trip_id, t.shape_id, split_part(t.trip_id,'_',2) kind,
       string_agg(st.stop_id, ',' ORDER BY st.seq) pat, count(*) n_stops, min(arr) start_s
FROM st JOIN trips t USING (trip_id)
GROUP BY ALL
""")

# Canonical pattern per route: most frequent FULL pattern; ties -> more stops.
c.execute("""
CREATE TABLE canon AS
SELECT route_id, pat, n_stops, shape_id, n_trips FROM (
  SELECT route_id, pat, any_value(n_stops) n_stops, mode(shape_id) shape_id, count(*) n_trips,
         row_number() OVER (PARTITION BY route_id
            ORDER BY (any_value(kind)='FULL') DESC, count(*) DESC, any_value(n_stops) DESC) rk
  FROM trip_pat GROUP BY route_id, pat
) WHERE rk=1
""")

stops = c.sql("SELECT stop_id, stop_code, stop_name, stop_lat::DOUBLE lat, stop_lon::DOUBLE lon FROM stops").df()
stops.to_parquet(OUT / "stops.parquet", index=False)
stop_idx = stops.set_index("stop_id")

# Median scheduled offset of each stop from trip start, over trips with the canonical pattern.
offs = c.sql("""
SELECT tp.route_id, st.seq, median(st.arr - tp.start_s) off_s
FROM trip_pat tp JOIN canon cn ON cn.route_id=tp.route_id AND cn.pat=tp.pat
JOIN st ON st.trip_id=tp.trip_id
GROUP BY ALL
""").df()
offs = offs.set_index(["route_id", "seq"])["off_s"]

canon = c.sql("SELECT * FROM canon").df()
shapes = c.sql("""SELECT shape_id, shape_pt_lat::DOUBLE lat, shape_pt_lon::DOUBLE lon,
                         shape_pt_sequence::INT s FROM shapes ORDER BY shape_id, s""").df()
shape_pts = {k: g[["lat", "lon"]].to_numpy() for k, g in shapes.groupby("shape_id", sort=False)}


def hav_vec(a, b):
    lat1, lon1, lat2, lon2 = map(np.radians, (a[:, 0], a[:, 1], b[:, 0], b[:, 1]))
    h = np.sin((lat2 - lat1) / 2) ** 2 + np.cos(lat1) * np.cos(lat2) * np.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371000 * np.arcsin(np.sqrt(h))


rs_rows, seg_rows = [], []
for r in canon.itertuples():
    sids = r.pat.split(",")
    st_ll = stop_idx.loc[sids, ["lat", "lon"]].to_numpy()
    shp = shape_pts.get(r.shape_id)
    # Snap each stop to the shape monotonically so we can cut road geometry per segment.
    snap = None
    if shp is not None and len(shp) > 1:
        snap, j = [], 0
        for p in st_ll:
            d = hav_vec(shp[j:], np.repeat(p[None, :], len(shp) - j, 0))
            # Take the first pass near the stop (within 150 m), not the global nearest point,
            # so routes that loop back past the same road don't jump ahead.
            near = np.flatnonzero(d < 150)
            if len(near):
                run_end = near[0]
                while run_end + 1 < len(d) and d[run_end + 1] < 150:
                    run_end += 1
                k = near[0] + int(np.argmin(d[near[0]: run_end + 1]))
            else:
                k = int(np.argmin(d))
            j = j + k
            snap.append(j)
    cum = np.concatenate([[0], np.cumsum(hav_vec(st_ll[:-1], st_ll[1:]))])
    if snap is not None:
        seg_len = hav_vec(shp[:-1], shp[1:])
        shp_cum = np.concatenate([[0], np.cumsum(seg_len)])
        along = shp_cum[snap]
        if np.all(np.diff(along) >= 0) and along[-1] > 0.6 * cum[-1]:
            cum = along - along[0]
    for i, sid in enumerate(sids):
        rs_rows.append((r.route_id, i, sid, float(cum[i]), float(offs.get((r.route_id, i), np.nan))))
        if i < len(sids) - 1:
            if snap is not None and snap[i + 1] > snap[i]:
                coords = shp[snap[i]: snap[i + 1] + 1]
            else:
                coords = st_ll[i: i + 2]
            seg_rows.append((r.route_id, i, json.dumps(np.round(coords[:, ::-1], 6).tolist())))

route_stops = pd.DataFrame(rs_rows, columns=["route_id", "seq", "stop_id", "dist_m", "sched_off_s"])
route_stops = route_stops.merge(stops, on="stop_id", how="left")
route_stops["sched_off_s"] = route_stops.groupby("route_id")["sched_off_s"].transform(
    lambda s: s.interpolate(limit_direction="both"))
route_stops.to_parquet(OUT / "route_stops.parquet", index=False)
pd.DataFrame(seg_rows, columns=["route_id", "seq", "coords_lonlat"]).to_parquet(OUT / "route_segments.parquet", index=False)

routes = c.sql("""
SELECT r.route_id, r.agency_id, r.route_long_name AS route_name, r.route_desc,
       regexp_extract(r.route_long_name, '(UP|DOWN)\\d*$') AS direction,
       regexp_replace(r.route_long_name, '(UP|DOWN)\\d*$', '') AS route_base,
       cn.n_stops, cn.n_trips AS canon_trips,
       (SELECT count(*) FROM trips t WHERE t.route_id=r.route_id) AS sched_trips
FROM routes r LEFT JOIN canon cn USING (route_id)
""").df()
lens = route_stops.groupby("route_id")["dist_m"].max().rename("length_m")
routes = routes.merge(lens, on="route_id", how="left")
routes.to_parquet(OUT / "routes.parquet", index=False)

sched = c.sql("""
SELECT route_id, (start_s // 3600) % 24 AS hour, count(*) AS sched_departures
FROM trip_pat GROUP BY ALL
""").df()
sched.to_parquet(OUT / "sched_supply.parquet", index=False)

# Scheduled bus passes per (route, canonical stop seq, hour): floor for GPS supply.
c.execute(f"CREATE TABLE rsx AS SELECT route_id, seq, stop_id FROM '{OUT}/route_stops.parquet'")
c.execute(f"""
COPY (
  SELECT tp.route_id, rsx.seq, (st.arr // 3600) % 24 AS hour, count(*) AS sched_passes
  FROM st JOIN trip_pat tp USING (trip_id)
  JOIN rsx ON rsx.route_id = tp.route_id AND rsx.stop_id = st.stop_id
  GROUP BY ALL
) TO '{OUT}/sched_passes.parquet' (FORMAT parquet)""")

print(f"routes={len(routes)} route_stops={len(route_stops)} segments={len(seg_rows)} "
      f"stops={len(stops)} with_geometry={sum(1 for s in seg_rows if len(json.loads(s[2]))>2)}")
