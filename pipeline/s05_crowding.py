"""Step 5: build the crowding table, operator summaries and planner travel-time tables.

Outputs (data/processed/):
  crowding.parquet      route x segment x daytype x hour: load estimate, interval, level, confidence
  route_hour.parquet    route x daytype x hour: peak load, where, buses/hour, extra buses needed
  route_bus.parquet     bus size mix per route (from GPS vehicle assignments)
  traveltime.parquet    route x segment x daytype x hour: median GPS travel time (s)
  headway.parquet       route x daytype x hour: buses per hour and headway
  model_meta.json       expansion factors, capacities and thresholds used
"""
import json
import numpy as np
import pandas as pd
from scipy.stats import gamma
from common import OUT, GPS_OUT
import model as M

c = M.fresh()
dt = c.sql("SELECT * FROM day_type").df()
print(dt.groupby("daytype").size().to_dict(), "holidays:", dt[dt.holiday].day.astype(str).tolist())

K = {s: M.expansion_factor(c, s)[0] for s in M.DTC_DAILY_RIDERS}
_, tot, ok = M.expansion_factor(c)
print(f"e-tickets/day={tot:.0f}, usable/day={ok:.0f}, uniform K={ {k: round(v,1) for k,v in K.items()} }")
calib = json.loads((OUT / "calibration.json").read_text())
GAMMA = calib["gamma"]
rk = M.build_route_k(c, GAMMA)
rk.to_parquet(OUT / "route_k.parquet", index=False)
wq = np.average(rk.K, weights=rk.ok_n.clip(lower=1e-9))
print(f"gamma={GAMMA:.2f}; route K: ticket-weighted mean {wq:.1f}, "
      f"p10 {rk.K.quantile(.1):.1f}, median {rk.K.median():.1f}, p90 {rk.K.quantile(.9):.1f}")

M.build_flows(c)
M.build_supply(c)
M.build_rates(c)

# ---------------------------------------------------------------- bus size per route
c.execute(f"""
CREATE OR REPLACE TABLE route_bus AS
WITH tr AS (
  SELECT t.vehicle_id, t.route_id, r.route_name
  FROM read_parquet('{GPS_OUT}/trips_*.parquet') t JOIN '{OUT}/routes.parquet' r USING (route_id)
  WHERE t.n_pings >= 30
), veh AS (   -- a bus that mostly runs DEVi ('D-' routes) is a 9 m bus
  SELECT vehicle_id, avg((route_name LIKE 'D-%')::INT) > 0.5 AS is9 FROM tr GROUP BY 1
)
, agg AS (
  SELECT tr.route_id, avg(veh.is9::INT) AS s9, count(*) AS gps_trips
  FROM tr JOIN veh USING (vehicle_id) GROUP BY 1
)
SELECT r.route_id, r.route_name,
       coalesce(agg.s9, CASE WHEN r.route_name LIKE 'D-%' THEN 1 ELSE 0 END) AS share_9m,
       coalesce(agg.gps_trips, 0) AS gps_trips
FROM '{OUT}/routes.parquet' r LEFT JOIN agg USING (route_id)
""")
rb = c.sql("SELECT * FROM route_bus").df()
rb["seats"] = rb.share_9m * M.BUS["9m"]["seats"] + (1 - rb.share_9m) * M.BUS["12m"]["seats"]
rb["capacity"] = rb.share_9m * M.BUS["9m"]["capacity"] + (1 - rb.share_9m) * M.BUS["12m"]["capacity"]
rb.to_parquet(OUT / "route_bus.parquet", index=False)

# ---------------------------------------------------------------- crowding table
cr = c.sql("SELECT * FROM rates").df()
cr = cr.merge(rb[["route_id", "seats", "capacity"]], on="route_id", how="left")
alpha = cr.n + M.M_PSEUDO * cr.prior_rate.fillna(0)
beta = cr.E + M.M_PSEUDO
a = np.maximum(alpha.to_numpy(), 1e-6)
cr["load_lo"] = cr.K.to_numpy() * gamma.ppf(0.1, a, scale=1 / beta.to_numpy())
cr["load_hi"] = cr.K.to_numpy() * gamma.ppf(0.9, a, scale=1 / beta.to_numpy())
cr["buses_per_day"] = cr.E / cr.daytype.map(dt.groupby("daytype").size())
# A bus cannot physically hold much more than ~2x its rated capacity (crush load). Estimates above
# that come from too few observed buses; cap them and flag the cell as low confidence.
cap_max = 2.0 * cr.capacity
cr["capped"] = cr.load > cap_max
for col in ("load", "load_lo", "load_hi"):
    cr[col] = np.minimum(cr[col], cap_max)
seat_thr = 0.85 * cr.seats
cr["level"] = np.select([cr.load <= seat_thr, cr.load <= cr.capacity], ["seats", "standing"], "crowded")
# confidence: enough tickets AND enough observed buses behind the estimate
cr["confidence"] = np.select([(cr.n >= 30) & (cr.E >= 20),
                              (cr.n >= 8) & (cr.E >= 8)], ["high", "medium"], "low")
print(f"capped cells: {cr.capped.mean():.2%} (bus-pass weighted {np.average(cr.capped, weights=cr.E):.2%}); "
      f"supply from timetable floor: {np.average(cr.supply_from_timetable.fillna(False), weights=cr.E):.2%}")
keep = ["route_id", "seq", "daytype", "hour", "n", "E", "buses_per_day", "raw_rate", "prior_rate",
        "post_rate", "K", "load", "load_lo", "load_hi", "seats", "capacity", "level", "confidence",
        "capped", "supply_from_timetable"]
cr = cr[keep]
for col in ["n", "E", "buses_per_day", "load", "load_lo", "load_hi", "seats", "capacity"]:
    cr[col] = cr[col].astype("float32").round(2)
cr.to_parquet(OUT / "crowding.parquet", index=False)
print("crowding rows", len(cr))
print("level share (weighted by bus passes, 6-22h):",
      cr[cr.hour.between(6, 22)].groupby("level").E.sum().div(cr[cr.hour.between(6, 22)].E.sum()).round(3).to_dict())
print("confidence share (weighted by bus passes):", cr.groupby("confidence").E.sum().div(cr.E.sum()).round(3).to_dict())

# ---------------------------------------------------------------- operator summary
g = cr.sort_values("load", ascending=False).groupby(["route_id", "daytype", "hour"], as_index=False)
rh = g.agg(peak_load=("load", "first"), peak_seq=("seq", "first"), capacity=("capacity", "first"),
           seats=("seats", "first"), buses_per_day=("buses_per_day", "median"),
           mean_load=("load", "mean"), n=("n", "sum"), confidence=("confidence", "first"),
           capped=("capped", "first"))
over = cr.assign(excess=np.maximum(cr.load - cr.capacity, 0) * cr.buses_per_day) \
         .groupby(["route_id", "daytype", "hour"], as_index=False).excess.sum()
rh = rh.merge(over, on=["route_id", "daytype", "hour"])
rh["extra_buses"] = np.ceil(np.maximum(rh.buses_per_day * (rh.peak_load / rh.capacity - 1), 0))
rh["level"] = np.select([rh.peak_load <= 0.85 * rh.seats, rh.peak_load <= rh.capacity], ["seats", "standing"], "crowded")
rh.to_parquet(OUT / "route_hour.parquet", index=False)

# ---------------------------------------------------------------- travel times and headways
c.execute(f"""
COPY (
  SELECT g.route_id, g.seq, dt.daytype, g.hour,
         sum(g.tt_med * g.tt_n) / sum(g.tt_n) AS tt_s, sum(g.tt_n) AS tt_n
  FROM '{OUT}/gps_hourly.parquet' g JOIN day_type dt USING (day)
  WHERE g.tt_n > 0 GROUP BY ALL
) TO '{OUT}/traveltime.parquet' (FORMAT parquet)""")
c.execute(f"""
COPY (
  WITH p AS (
    SELECT g.route_id, dt.daytype, g.hour, g.seq,
           sum(g.passes * coalesce(cv.cov_factor, 1)) / count(DISTINCT g.day) AS bph,
           count(DISTINCT g.day) AS days
    FROM '{OUT}/gps_hourly.parquet' g JOIN day_type dt USING (day)
    LEFT JOIN coverage cv USING (route_id, seq)
    WHERE g.passes > 0 GROUP BY g.route_id, dt.daytype, g.hour, g.seq
  ), nd AS (SELECT daytype, count(*) nd FROM day_type GROUP BY 1)
  SELECT route_id, daytype, hour,
         median(bph * days / nd.nd) AS buses_per_hour
  FROM p JOIN nd USING (daytype) GROUP BY ALL
) TO '{OUT}/headway.parquet' (FORMAT parquet)""")

meta = {"K": K, "gamma": GAMMA, "calibration": calib, "route_K_ticket_weighted": float(wq), "e_tickets_per_day": tot, "usable_tickets_per_day": ok, "bus": M.BUS,
        "seat_threshold": 0.85, "alight_early": M.ALIGHT_EARLY, "alight_late": M.ALIGHT_LATE,
        "m_pseudo": M.M_PSEUDO, "dtc_daily_riders": M.DTC_DAILY_RIDERS,
        "day_types": {str(r.day): r.daytype for r in dt.itertuples()},
        "holidays": dt[dt.holiday].day.astype(str).tolist()}
(OUT / "model_meta.json").write_text(json.dumps(meta, indent=2))
print("done")
