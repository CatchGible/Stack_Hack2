"""Step 6: validation checks and figures for the technical note.

Writes docs/figures/*.png and docs/validation_results.json, and prints a summary.
"""
import json
import glob
import numpy as np
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from scipy.stats import spearmanr
from common import OUT, GPS_OUT, ROOT
import model as M

FIG = ROOT / "docs" / "figures"
FIG.mkdir(parents=True, exist_ok=True)
plt.rcParams.update({"figure.dpi": 130, "font.size": 9, "axes.spines.top": False, "axes.spines.right": False})
COL = {"seats": "#15803d", "standing": "#c27803", "crowded": "#c81e1e",
       "weekday": "#1f5fbf", "saturday": "#7c3aed", "sunday": "#c2410c"}
R = {}

c = M.fresh()
cr = pd.read_parquet(OUT / "crowding.parquet")
routes = pd.read_parquet(OUT / "routes.parquet")
dt = c.sql("SELECT * FROM day_type").df()

# ------------------------------------------------------------------ V1 ticket processing
t = pd.read_parquet(OUT / "tickets_clean.parquet", columns=["status", "route_method", "board_seq", "route_id",
                                                             "gps_route_id", "lat", "lon", "gap_before_s"])
R["ticket_status_share"] = t.status.value_counts(normalize=True).round(4).to_dict()
R["route_method_share"] = t.route_method.value_counts(normalize=True).round(4).to_dict()
lk = t[t.gps_route_id.notna() & (t.gap_before_s.abs() <= 120)]
R["linked_tickets"] = int(len(lk))
R["route_agrees_with_gps"] = float((lk.route_id == lk.gps_route_id).mean())

# boarding stop by name vs where the bus actually was (GPS)
rs = pd.read_parquet(OUT / "route_stops.parquet")
s = t[(t.status == "ok") & t.lat.notna() & (t.gap_before_s.abs() <= 60) & (t.route_id == t.gps_route_id)]
s = s.sample(min(len(s), 150_000), random_state=0)
diffs = []
for rid, g in s.groupby("route_id"):
    st = rs[rs.route_id == rid]
    d = np.hypot((g.lat.to_numpy()[:, None] - st.lat.to_numpy()) * 111320,
                 (g.lon.to_numpy()[:, None] - st.lon.to_numpy()) * 111320 * 0.877)
    ok = d.min(1) < 300
    diffs.append(g.board_seq.to_numpy()[ok] - st.seq.to_numpy()[d.argmin(1)][ok])
diffs = np.concatenate(diffs)
R["board_vs_gps"] = {"n": int(len(diffs)), "exact": float((diffs == 0).mean()),
                     "within_1": float((np.abs(diffs) <= 1).mean()), "within_2": float((np.abs(diffs) <= 2).mean()),
                     "bus_one_stop_ahead": float((diffs == -1).mean())}
fig, ax = plt.subplots(figsize=(5, 2.6))
vals, cnts = np.unique(np.clip(diffs, -5, 5), return_counts=True)
ax.bar(vals, cnts / cnts.sum(), color="#1f5fbf")
ax.set_xlabel("ticket boarding stop − stop where GPS put the bus (stops; clipped at ±5)")
ax.set_ylabel("share of tickets"); ax.set_title("Ticket stop names vs GPS position at sale time")
fig.tight_layout(); fig.savefig(FIG / "v1_stop_match.png"); plt.close(fig)

# ------------------------------------------------------------------ V2 peaks and day types
raw = c.sql(f"""SELECT dt.daytype, hour(t.created_at) h, count(*) / count(DISTINCT t.day) n
               FROM '{OUT}/tickets_raw.parquet' t JOIN day_type dt USING (day) GROUP BY ALL""").df()
fig, axes = plt.subplots(1, 2, figsize=(9, 3))
for d, g in raw.groupby("daytype"):
    g = g.sort_values("h"); axes[0].plot(g.h, g.n, label=d, color=COL[d], lw=2)
axes[0].set_title("E-tickets per hour (average day)"); axes[0].set_xlabel("hour"); axes[0].legend(frameon=False)
sh = cr[cr.hour.between(5, 23)].groupby(["daytype", "hour"]).apply(
    lambda g: np.average(g.load, weights=g.E), include_groups=False).rename("avg_load").reset_index()
for d, g in sh.groupby("daytype"):
    axes[1].plot(g.hour, g.avg_load, label=d, color=COL[d], lw=2)
axes[1].set_title("Estimated average load per bus (all riders)"); axes[1].set_xlabel("hour")
fig.tight_layout(); fig.savefig(FIG / "v2_peaks.png"); plt.close(fig)
wk = raw[raw.daytype == "weekday"].set_index("h").n.sort_index()
R["peaks"] = {"am_peak_hour": int(wk.loc[5:12].idxmax()), "pm_peak_hour": int(wk.loc[13:23].idxmax()),
              "am_to_midday_ratio": float(wk.loc[8:10].mean() / wk.loc[12:15].mean())}
per_day = dt.groupby("daytype").tickets.mean()
R["tickets_per_day"] = per_day.round(0).to_dict()
R["saturday_vs_weekday"] = float(per_day["saturday"] / per_day["weekday"])
R["sunday_vs_weekday"] = float(per_day["sunday"] / per_day["weekday"])
R["holidays"] = dt[dt.holiday].day.astype(str).tolist()

lv = cr[cr.daytype == "weekday"].groupby(["hour", "level"]).E.sum().unstack(fill_value=0)
lv = lv.div(lv.sum(1), axis=0).loc[5:23]
fig, ax = plt.subplots(figsize=(6.5, 2.8))
bottom = np.zeros(len(lv))
for l in ["seats", "standing", "crowded"]:
    ax.bar(lv.index, lv[l], bottom=bottom, color=COL[l], label={"seats": "Seats available", "standing": "Standing room", "crowded": "Crowded"}[l])
    bottom += lv[l].to_numpy()
ax.set_ylabel("share of bus-stop passes"); ax.set_xlabel("hour (weekday)")
ax.set_title("Crowding across the network by hour"); ax.legend(frameon=False, ncol=3, loc="upper center", bbox_to_anchor=(0.5, -0.22))
fig.tight_layout(); fig.savefig(FIG / "v2_levels_by_hour.png"); plt.close(fig)
R["weekday_crowded_share_8_10"] = float(lv.loc[8:10, "crowded"].mean())
R["weekday_crowded_share_12_15"] = float(lv.loc[12:15, "crowded"].mean())

# ------------------------------------------------------------------ V3 busiest corridors
rh = pd.read_parquet(OUT / "route_hour.parquet").merge(routes[["route_id", "route_name", "route_desc"]], on="route_id")
top = (rh[(rh.daytype == "weekday") & rh.hour.between(7, 21)].sort_values("excess", ascending=False)
       .drop_duplicates("route_id").head(15))
names = rs.set_index(["route_id", "seq"]).stop_name
top["busiest_stretch"] = [f"{names.get((r, s))} → {names.get((r, s + 1))}" for r, s in zip(top.route_id, top.peak_seq)]
R["top_routes"] = top[["route_name", "route_desc", "hour", "peak_load", "capacity", "buses_per_day", "extra_buses",
                       "busiest_stretch", "confidence"]].round(1).to_dict("records")

seg = pd.read_parquet(OUT / "route_segments.parquet")
ids = rs[["route_id", "seq", "stop_id"]]
h9 = cr[(cr.daytype == "weekday") & (cr.hour == 9)].merge(ids, on=["route_id", "seq"])
h9 = h9.merge(ids.assign(seq=ids.seq - 1).rename(columns={"stop_id": "stop_b"}), on=["route_id", "seq"])
# one line per road stretch (stop pair): bus-weighted average load across all routes using it
agg = h9.assign(wl=h9.load * h9.E, ws=h9.seats * h9.E, wc=h9.capacity * h9.E).groupby(["stop_id", "stop_b"]).agg(
    wl=("wl", "sum"), ws=("ws", "sum"), wc=("wc", "sum"), E=("E", "sum"),
    route_id=("route_id", "first"), seq=("seq", "first")).reset_index()
agg["load"], agg["seats"], agg["cap"] = agg.wl / agg.E, agg.ws / agg.E, agg.wc / agg.E
agg["level"] = np.select([agg.load <= 0.85 * agg.seats, agg.load <= agg.cap], ["seats", "standing"], "crowded")
agg["bph"] = agg.E / dt[dt.daytype == "weekday"].shape[0]
agg = agg.merge(seg, on=["route_id", "seq"])
R["map_0900_stretch_share"] = agg.groupby("level").E.sum().div(agg.E.sum()).round(3).to_dict()
fig, ax = plt.subplots(figsize=(6.5, 6.5))
for lvl, a in [("seats", 0.35), ("standing", 0.8), ("crowded", 0.95)]:
    for row in agg[agg.level == lvl].itertuples():
        xy = np.array(json.loads(row.coords_lonlat))
        ax.plot(xy[:, 0], xy[:, 1], color=COL[lvl], lw=0.3 + min(row.bph, 60) / 20, alpha=a, solid_capstyle="round")
ax.set_xlim(76.84, 77.42); ax.set_ylim(28.40, 28.88); ax.set_aspect(1 / np.cos(np.radians(28.6)))
ax.set_xticks([]); ax.set_yticks([])
ax.set_title("Weekday 09:00 — typical bus on each road stretch\n(green seats · amber standing · red crowded; width = buses/hour)")
fig.tight_layout(); fig.savefig(FIG / "v3_map_0900.png"); plt.close(fig)

# ------------------------------------------------------------------ V4 week-over-week stability
def fit(day_filter, tag):
    M.build_flows(c, day_filter, f"flows_{tag}")
    M.build_supply(c, day_filter, f"supply_{tag}")
    # day counts for scaling: temporarily restrict day_type
    M.build_rates(c, f"flows_{tag}", f"supply_{tag}", f"rates_{tag}")
    return c.sql(f"SELECT * FROM rates_{tag}").df()

c.execute("CREATE OR REPLACE TABLE day_type_all AS SELECT * FROM day_type")
c.execute("CREATE OR REPLACE TABLE route_k AS SELECT * FROM read_parquet(?)", [str(OUT / "route_k.parquet")])
halves = {}
for tag, cond in [("a", "t.day <= DATE '2026-10-15'"), ("b", "t.day > DATE '2026-10-15'")]:
    c.execute(f"CREATE OR REPLACE TABLE day_type AS SELECT * FROM day_type_all t WHERE {cond}")
    halves[tag] = fit(cond, tag)
c.execute("CREATE OR REPLACE TABLE day_type AS SELECT * FROM day_type_all")
rb = pd.read_parquet(OUT / "route_bus.parquet")[["route_id", "seats", "capacity"]]
a, b = halves["a"], halves["b"]
m = a.merge(b, on=["route_id", "seq", "daytype", "hour"], suffixes=("_a", "_b")).merge(rb, on="route_id")
m = m[(m.daytype == "weekday") & m.hour.between(6, 22)]
def lvl(x, s, cap): return np.select([x <= 0.85 * s, x <= cap], [0, 1], 2)
m["la"] = lvl(m.load_a, m.seats, m.capacity); m["lb"] = lvl(m.load_b, m.seats, m.capacity)
m["conf"] = np.select([m.n_a >= 30, m.n_a >= 8], ["high", "medium"], "low")
stab = {}
for conf, g in list(m.groupby("conf")) + [("all", m)]:
    w = g.E_a + g.E_b
    stab[conf] = {"cells": int(len(g)),
                  "spearman_load": float(spearmanr(g.load_a, g.load_b).statistic),
                  "same_level": float(np.average(g.la == g.lb, weights=w)),
                  "within_one_level": float(np.average(np.abs(g.la - g.lb) <= 1, weights=w)),
                  "median_abs_rel_diff": float(np.median(np.abs(g.load_a - g.load_b) / np.maximum((g.load_a + g.load_b) / 2, 1)))}
R["week_over_week"] = stab
# route-hour peak level stability (what the operator view shows)
pa = m.groupby(["route_id", "hour"]).agg(pa=("load_a", "max"), pb=("load_b", "max"), cap=("capacity", "first"),
                                         s=("seats", "first"), n=("n_a", "sum"))
pa = pa[pa.n >= 30]
R["route_hour_peak_spearman"] = float(spearmanr(pa.pa, pa.pb).statistic)
fig, ax = plt.subplots(figsize=(4, 4))
samp = m[m.conf != "low"].sample(min(20000, (m.conf != "low").sum()), random_state=0)
ax.scatter(samp.load_a, samp.load_b, s=2, alpha=0.2, color="#1f5fbf")
lim = np.nanpercentile(samp[["load_a", "load_b"]].to_numpy(), 99)
ax.plot([0, lim], [0, lim], color="k", lw=0.8); ax.set_xlim(0, lim); ax.set_ylim(0, lim)
ax.set_xlabel("load estimated from 1–15 Oct"); ax.set_ylabel("load estimated from 16–31 Oct")
ax.set_title("Same stretch & hour, two halves of October\n(weekday, medium/high confidence)")
fig.tight_layout(); fig.savefig(FIG / "v4_stability.png"); plt.close(fig)

# ------------------------------------------------------------------ V5 dwell calibration
grp = pd.read_parquet(OUT / "calibration_groups.parquet")
cal = json.loads((OUT / "calibration.json").read_text())
fig, ax = plt.subplots(figsize=(4.6, 3.2))
ax.errorbar(grp.e_per_trip_median, grp.slope_s_per_eticket, yerr=1.96 * grp.slope_se, fmt="o", color="#1f5fbf")
xs = np.geomspace(grp.e_per_trip_median.min(), grp.e_per_trip_median.max())
k0 = np.exp(np.mean(np.log(grp.slope_s_per_eticket.clip(lower=1e-3)) - cal["fit"]["elasticity"] * np.log(grp.e_per_trip_median)))
ax.plot(xs, k0 * xs ** cal["fit"]["elasticity"], color="k", lw=1, label=f"fit: slope ∝ e^{cal['fit']['elasticity']:.2f}")
ax.set_xscale("log"); ax.set_yscale("log")
from matplotlib.ticker import FixedLocator, NullLocator, FuncFormatter
ax.xaxis.set_major_locator(FixedLocator([0.2, 0.5, 1, 2, 5, 10])); ax.xaxis.set_minor_locator(NullLocator())
ax.yaxis.set_major_locator(FixedLocator([1, 2, 5, 10, 20, 50])); ax.yaxis.set_minor_locator(NullLocator())
fmt = FuncFormatter(lambda v, _: f"{v:g}"); ax.xaxis.set_major_formatter(fmt); ax.yaxis.set_major_formatter(fmt)
ax.set_xlabel("route e-tickets per bus trip (group median)"); ax.set_ylabel("extra dwell per e-ticket (s)")
ax.set_title("Stop dwell time added per e-ticket rider"); ax.legend(frameon=False)
fig.tight_layout(); fig.savefig(FIG / "v5_dwell_calibration.png"); plt.close(fig)
R["calibration"] = cal

# ------------------------------------------------------------------ V6 sensitivity
base = cr[(cr.daytype == "weekday") & cr.hour.between(8, 10)]
sens = {}
for scen, riders in M.DTC_DAILY_RIDERS.items():
    f = riders / M.DTC_DAILY_RIDERS["mid"]
    l = lvl(base.load * f, base.seats, base.capacity)
    sens[f"riders_{scen}"] = {"crowded_share_8_10": float(np.average(l == 2, weights=base.E)),
                              "standing_or_worse_8_10": float(np.average(l >= 1, weights=base.E))}
R["sensitivity_ridership"] = sens
# alighting smear sensitivity: rebuild flows with different smear
res = {}
orig = (M.ALIGHT_EARLY, M.ALIGHT_LATE)
for e in (0.0, 0.3):
    M.ALIGHT_EARLY = M.ALIGHT_LATE = e
    M.build_flows(c, "TRUE", "flows_s"); M.build_supply(c, "TRUE", "supply_s")
    M.build_rates(c, "flows_s", "supply_s", "rates_s")
    x = c.sql("SELECT route_id, seq, daytype, hour, load FROM rates_s WHERE daytype='weekday'").df()
    j = x.merge(cr[cr.daytype == "weekday"][["route_id", "seq", "hour", "load", "seats", "capacity", "E"]],
                on=["route_id", "seq", "hour"], suffixes=("_s", ""))
    res[f"smear_{e}"] = float(np.average(lvl(j.load_s, j.seats, j.capacity) == lvl(j.load, j.seats, j.capacity), weights=j.E))
M.ALIGHT_EARLY, M.ALIGHT_LATE = orig
R["sensitivity_alighting_same_level"] = res
R["sensitivity_gamma_note"] = "gamma=1 (uniform scale factor) puts 717A at ~385 on board at 09:00 — physically impossible; see note"

# ------------------------------------------------------------------ V7 travel times: GPS vs timetable, holdout
gh = pd.read_parquet(OUT / "gps_hourly.parquet", columns=["day", "route_id", "seq", "hour", "tt_med", "tt_n"])
gh["day"] = pd.to_datetime(gh.day).dt.date.astype(str)
gh = gh.merge(dt.assign(day=dt.day.astype(str))[["day", "daytype"]], on="day")
sched = rs.sort_values(["route_id", "seq"]).assign(stt=lambda d: d.groupby("route_id").sched_off_s.diff(-1).mul(-1))
w = gh[gh.tt_n > 0].merge(sched[["route_id", "seq", "stt"]], on=["route_id", "seq"])
w = w[(w.stt > 0) & (w.daytype == "weekday")]
ratio = w.groupby("hour").apply(lambda g: np.sum(g.tt_med * g.tt_n) / np.sum(g.stt * g.tt_n), include_groups=False)
fig, ax = plt.subplots(figsize=(5.5, 2.6))
ax.plot(ratio.loc[5:23].index, ratio.loc[5:23].to_numpy(), color="#1f5fbf", lw=2)
ax.axhline(1, color="k", lw=0.6); ax.set_xlabel("hour (weekday)"); ax.set_ylabel("GPS time ÷ timetable time")
ax.set_title("Observed bus travel time relative to the timetable")
fig.tight_layout(); fig.savefig(FIG / "v7_tt_ratio.png"); plt.close(fig)
R["tt_ratio_by_hour"] = ratio.loc[5:23].round(3).to_dict()

# holdout: model from 1-24 Oct predicts trips on 25-31 Oct (stop-to-stop times of whole GPS trips)
train = gh[gh.day <= "2026-10-24"]
tt_tr = train.groupby(["route_id", "seq", "daytype", "hour"]).apply(
    lambda g: np.sum(g.tt_med * g.tt_n) / np.sum(g.tt_n), include_groups=False).rename("tt").reset_index()
tt_map = tt_tr.set_index(["route_id", "seq", "daytype", "hour"]).tt
stt_map = sched.set_index(["route_id", "seq"]).stt
dist = rs.set_index(["route_id", "seq"]).dist_m
errs = []
rng = np.random.default_rng(1)
for f in sorted(glob.glob(str(GPS_OUT / "visits_2026_10_2[5-9].parquet")) + glob.glob(str(GPS_OUT / "visits_2026_10_3*.parquet"))):
    day = f.split("visits_")[1][:-8].replace("_", "-")
    dtp = dt.set_index(dt.day.astype(str)).daytype[day]
    v = pd.read_parquet(f)
    trips = v.trip_id.unique()
    for tid in rng.choice(trips, min(500, len(trips)), replace=False):
        g = v[v.trip_id == tid].sort_values("seq")
        g = g[g.t_near > g.t_near.cummax().shift(fill_value=-1)]
        if len(g) < 8:
            continue
        a, b = g.iloc[0], g.iloc[-1]
        obs = b.t_near - a.t_near
        rid = a.route_id
        if obs < 600 or b.seq - a.seq < 8:
            continue
        t = pd.Timestamp(a.t_near, unit="s", tz="UTC").tz_convert("Asia/Kolkata")
        pred, sc, ok = 0.0, 0.0, True
        for s_ in range(int(a.seq), int(b.seq)):
            h = (t + pd.Timedelta(seconds=pred)).hour
            x = tt_map.get((rid, s_, dtp, h))
            st_ = stt_map.get((rid, s_))
            if st_ is None or not np.isfinite(st_):
                ok = False; break
            pred += x if x is not None and np.isfinite(x) else st_
            sc += st_
        if ok:
            errs.append({"obs": obs, "pred": pred, "sched": sc, "hour": t.hour})
E = pd.DataFrame(errs)
E["ape_model"] = (E.pred - E.obs).abs() / E.obs
E["ape_sched"] = (E.sched - E.obs).abs() / E.obs
R["tt_holdout"] = {"trips": int(len(E)), "mape_gps_model": float(E.ape_model.median()),
                   "mape_timetable": float(E.ape_sched.median()),
                   "mean_ape_gps_model": float(E.ape_model.mean()), "mean_ape_timetable": float(E.ape_sched.mean()),
                   "within_10pct_model": float((E.ape_model <= 0.1).mean()),
                   "within_10pct_timetable": float((E.ape_sched <= 0.1).mean())}
fig, ax = plt.subplots(figsize=(4, 4))
ax.scatter(E.obs / 60, E.pred / 60, s=3, alpha=0.3, label="GPS model", color="#1f5fbf")
ax.scatter(E.obs / 60, E.sched / 60, s=3, alpha=0.3, label="timetable", color="#c2410c")
mx = np.percentile(E.obs / 60, 99); ax.plot([0, mx], [0, mx], color="k", lw=0.8)
ax.set_xlim(0, mx); ax.set_ylim(0, mx); ax.legend(frameon=False, markerscale=4)
ax.set_xlabel("observed trip time (min), 25–31 Oct"); ax.set_ylabel("predicted (min)")
ax.set_title("Held-out GPS trips")
fig.tight_layout(); fig.savefig(FIG / "v7_tt_holdout.png"); plt.close(fig)

(ROOT / "docs" / "validation_results.json").write_text(json.dumps(R, indent=2, default=str))
print(json.dumps({k: v for k, v in R.items() if k not in ("top_routes", "tt_ratio_by_hour")}, indent=1, default=str))
print(pd.DataFrame(R["top_routes"]).to_string())
