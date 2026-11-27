"""Step 4.5: estimate how much e-ticket adoption varies between routes, using GPS dwell times.

Problem: e-tickets are a sample of riders whose share (penetration) differs by route. A single
city-wide scale factor would make routes with many e-tickets look impossibly full.

Idea: buses stay longer at a stop when more people get on and off. If penetration were the
same everywhere, one extra e-ticket boarding/alighting would add the same dwell time on every
route. If a route's e-tickets are a larger share of its riders, each e-ticket stands for fewer
people and adds less dwell time. So the dwell-time slope per e-ticket, compared across groups
of routes with different e-ticket intensity, tells us how penetration scales with intensity.

Model: penetration_r ∝ e_r^(1-γ), where e_r = e-tickets per bus trip on route r.
  γ = 1  -> same penetration everywhere (one scale factor)
  γ = 0  -> all routes carry the same riders per trip; e-ticket differences are all adoption
dwell slope per e-ticket ∝ 1/penetration ∝ e_r^-(1-γ)  ->  regress log(slope) on log(e_r).
Output: data/processed/calibration.json and calibration_groups.parquet
"""
import json
import numpy as np
import pandas as pd
from common import OUT, con
import model as M

c = M.fresh()
# e-tickets per GPS trip per route (weekdays)
c.execute(f"""
CREATE TABLE route_int AS
WITH tk AS (
  SELECT route_id, count(*) n FROM '{OUT}/tickets_clean.parquet' t JOIN day_type USING (day)
  WHERE status='ok' AND daytype='weekday' GROUP BY 1
), tr AS (
  SELECT g.route_id, sum(g.passes) passes FROM '{OUT}/gps_hourly.parquet' g JOIN day_type USING (day)
  WHERE daytype='weekday' AND g.seq = 0 GROUP BY 1
), trips AS (   -- trips = max passes over the first few stops (stop 0 is often missed)
  SELECT g.route_id, max(p) trips FROM (
    SELECT route_id, seq, sum(passes) p FROM '{OUT}/gps_hourly.parquet' g JOIN day_type USING (day)
    WHERE daytype='weekday' AND seq <= 5 GROUP BY 1, 2) g GROUP BY 1
)
SELECT trips.route_id, coalesce(tk.n, 0) tickets, trips.trips,
       coalesce(tk.n, 0) / trips.trips AS e_per_trip
FROM trips LEFT JOIN tk USING (route_id) WHERE trips.trips >= 50
""")

# activity (e-ticket boardings + alightings) per bus at each stop-hour, and dwell
c.execute(f"""
CREATE TABLE cell AS
WITH t AS (
  SELECT route_id, board_seq::INT b, alight_seq::INT a, ts, passenger_count p FROM '{OUT}/tickets_clean.parquet'
  JOIN day_type USING (day) WHERE status='ok' AND daytype='weekday'
), rs AS (SELECT route_id, seq, sched_off_s, stop_id FROM '{OUT}/route_stops.parquet'),
act AS (
  SELECT route_id, b AS seq, hour(to_timestamp(ts)) AS hour, sum(p) AS x FROM t GROUP BY ALL
  UNION ALL
  SELECT t.route_id, t.a, hour(to_timestamp(t.ts + r2.sched_off_s - r1.sched_off_s)::TIMESTAMPTZ), sum(t.p)
  FROM t JOIN rs r1 ON r1.route_id=t.route_id AND r1.seq=t.b JOIN rs r2 ON r2.route_id=t.route_id AND r2.seq=t.a
  GROUP BY ALL
), act2 AS (SELECT route_id, seq, hour, sum(x) x FROM act GROUP BY ALL),
g AS (
  SELECT route_id, seq, hour, sum(passes) passes, sum(dwell_med * dwell_n) / sum(dwell_n) dwell, sum(dwell_n) dn
  FROM '{OUT}/gps_hourly.parquet' JOIN day_type USING (day)
  WHERE daytype='weekday' AND dwell_n > 0 GROUP BY ALL
)
SELECT g.*, coalesce(act2.x, 0) / g.passes AS act_per_bus, rs.stop_id
FROM g LEFT JOIN act2 USING (route_id, seq, hour) JOIN rs USING (route_id, seq)
WHERE g.seq > 0 AND g.passes >= 10 AND g.hour BETWEEN 6 AND 22
""")
cell = c.sql("SELECT cell.*, ri.e_per_trip FROM cell JOIN route_int ri USING (route_id)").df()
last = pd.read_parquet(OUT / "route_stops.parquet").groupby("route_id").seq.max()
cell = cell[cell.seq < cell.route_id.map(last)]
cell = cell[cell.dwell < 600]
# within-stop comparison: subtract each stop's typical dwell (signals, bus bays, geometry)
cell["excess"] = cell.dwell - cell.groupby("stop_id").dwell.transform("median")

cell["grp"] = pd.qcut(cell.e_per_trip.rank(method="first"), 8, labels=False)
def slope(S):
    """Weighted least-squares slope from summed statistics [Σw, Σwx, Σwy, Σwx², Σwxy]."""
    sw, sx, sy, sxx, sxy = S
    return (sw * sxy - sx * sy) / (sw * sxx - sx * sx)


rows = []
rng = np.random.default_rng(0)
for gid, g in cell.groupby("grp"):
    w, x, y = g.passes.to_numpy(float), g.act_per_bus.to_numpy(float), g.excess.to_numpy(float)
    stats = pd.DataFrame({"r": g.route_id.to_numpy(), "w": w, "wx": w * x, "wy": w * y,
                          "wxx": w * x * x, "wxy": w * x * y}).groupby("r").sum().to_numpy()
    b = slope(stats.sum(0))
    # bootstrap over routes (routes are the independent units)
    bs = [slope(stats[rng.integers(0, len(stats), len(stats))].sum(0)) for _ in range(300)]
    rows.append({"group": int(gid), "e_per_trip_median": float(g.e_per_trip.median()),
                 "routes": int(g.route_id.nunique()), "cells": len(g),
                 "slope_s_per_eticket": float(b), "slope_se": float(np.std(bs)),
                 "mean_act_per_bus": float(np.average(x, weights=w))})
grp = pd.DataFrame(rows)
grp.to_parquet(OUT / "calibration_groups.parquet", index=False)
print(grp.round(3).to_string())

ok = grp.slope_s_per_eticket > 0
gamma = 0.5
fit = None
if ok.sum() >= 4:
    x = np.log(grp.e_per_trip_median[ok]); y = np.log(grp.slope_s_per_eticket[ok])
    wts = 1 / np.maximum(grp.slope_se[ok] / grp.slope_s_per_eticket[ok], 0.05) ** 2
    A = np.column_stack([np.ones(ok.sum()), x])
    coef = np.linalg.lstsq(A * np.sqrt(wts.to_numpy())[:, None], y * np.sqrt(wts), rcond=None)[0]
    elasticity = coef[1]                    # = -(1-γ)
    gamma_est = 1 + elasticity
    fit = {"elasticity": float(elasticity), "gamma_raw": float(gamma_est)}
    gamma = float(np.clip(gamma_est, 0.0, 1.0))
print("fit:", fit, "-> gamma used:", gamma)

ri = c.sql("SELECT * FROM route_int").df()
json.dump({"gamma": gamma, "fit": fit, "method": "dwell-slope by route e-ticket intensity",
           "system_e_per_trip": float(ri.tickets.sum() / ri.trips.sum())},
          open(OUT / "calibration.json", "w"), indent=2)
ri.to_parquet(OUT / "route_intensity.parquet", index=False)
