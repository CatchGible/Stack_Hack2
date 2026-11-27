"""Journey planner with GPS travel times and crowding.

Frequency-based router over the GTFS route network:
  walk -> wait (half the observed headway) -> ride -> [walk/transfer -> wait -> ride] -> walk
Ride times come from GPS (median segment time for that route, day type and hour),
falling back to the timetable scaled by the route's observed speed. Every leg carries
the crowding estimate for the segments it rides, at the time the bus is expected there.
Options are ranked by perceived time = time + comfort * crowding penalty.
"""
from __future__ import annotations

import json
import math
import pickle
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
P = ROOT / "data" / "processed"
CACHE = P / "planner_cache.pkl"

WALK_MS = 1.2            # walking speed (m/s)
WALK_DETOUR = 1.25       # straight line -> street distance
MAX_ACCESS_M = 900       # max walk to the first stop / from the last stop
MAX_TRANSFER_M = 300     # max walk between stops when changing buses
TRANSFER_PENALTY_S = 300
MAX_WAIT_S = 20 * 60
# In-vehicle time multipliers by crowding level (UK/European value-of-time literature,
# e.g. Wardman & Whelan 2011: seated in crowds ~1.1-1.3, standing ~1.5-2.0).
CROWD_MULT = {"seats": 1.0, "standing": 1.5, "crowded": 2.1, None: 1.0}
LEVEL_RANK = {"seats": 0, "standing": 1, "crowded": 2}
LEVEL_LABEL = {"seats": "Seats available", "standing": "Standing room", "crowded": "Crowded"}

HOLIDAYS = set()


def daytype_of(d: datetime) -> str:
    if d.date().isoformat() in HOLIDAYS or d.weekday() == 6:
        return "sunday"
    return "saturday" if d.weekday() == 5 else "weekday"


def hav(lat1, lon1, lat2, lon2):
    p = math.pi / 180
    a = (math.sin((lat2 - lat1) * p / 2) ** 2 +
         math.cos(lat1 * p) * math.cos(lat2 * p) * math.sin((lon2 - lon1) * p / 2) ** 2)
    return 12742000 * math.asin(math.sqrt(a))


@dataclass
class RouteData:
    route_id: str
    name: str
    desc: str
    stop_ids: list
    seq_of: dict                     # stop_id -> first seq on this route
    sched_tt: np.ndarray             # scheduled seconds per segment
    dist: np.ndarray                 # metres along route at each stop


@dataclass
class Network:
    stops: pd.DataFrame
    routes: dict
    stop_routes: dict                # stop_id -> [(route_id, seq)]
    grid: dict                       # (gy, gx) -> [stop_id]
    tt: dict                         # (route, daytype, hour) -> np.array seconds per segment (nan = none)
    speed_factor: dict               # (route, daytype, hour) -> observed / scheduled
    bph: dict                        # (route, daytype, hour) -> buses per hour
    crowd: dict                      # (route, daytype, hour) -> dict of arrays per segment
    meta: dict = field(default_factory=dict)


GRID = 0.005


def _cell(lat, lon):
    return int(lat // GRID), int(lon // GRID)


def build_network() -> Network:
    stops = pd.read_parquet(P / "stops.parquet")
    rs = pd.read_parquet(P / "route_stops.parquet")
    routes_df = pd.read_parquet(P / "routes.parquet").set_index("route_id")
    routes, stop_routes = {}, defaultdict(list)
    for rid, g in rs.sort_values(["route_id", "seq"]).groupby("route_id"):
        sids = g.stop_id.tolist()
        seq_of = {}
        for i, s in enumerate(sids):
            seq_of.setdefault(s, i)
            stop_routes[s].append((rid, i))
        off = g.sched_off_s.to_numpy(dtype=float)
        stt = np.diff(off)
        dist = g.dist_m.to_numpy(dtype=float)
        bad = ~np.isfinite(stt) | (stt <= 0)
        stt[bad] = np.diff(dist)[bad] / 5.0          # ~18 km/h if timetable gap is missing
        r = routes_df.loc[rid]
        routes[rid] = RouteData(rid, r.route_name, r.route_desc or "", sids, seq_of, stt, dist)
    grid = defaultdict(list)
    for s in stops.itertuples():
        grid[_cell(s.lat, s.lon)].append(s.stop_id)

    tt_df = pd.read_parquet(P / "traveltime.parquet")
    tt = {}
    sf = {}
    for (rid, dt, h), g in tt_df.groupby(["route_id", "daytype", "hour"]):
        if rid not in routes:
            continue
        arr = np.full(len(routes[rid].sched_tt), np.nan)
        idx = g.seq.to_numpy()
        ok = (idx < len(arr)) & (g.tt_n.to_numpy() >= 5)    # ignore thinly observed stretch-hours
        arr[idx[ok]] = g.tt_s.to_numpy()[ok]
        tt[(rid, dt, int(h))] = arr
        sched = routes[rid].sched_tt
        m = np.isfinite(arr)
        if m.sum() >= max(3, 0.3 * len(arr)):
            sf[(rid, dt, int(h))] = float(np.clip(np.nansum(arr[m]) / sched[m].sum(), 0.5, 2.5))
    # route-level typical speed factor (median over hours), used when an hour has no GPS data
    by_route = defaultdict(list)
    for (rid, dt, h), v in sf.items():
        by_route[(rid, dt)].append(v)
    for k, v in by_route.items():
        sf[(k[0], k[1], "all")] = float(np.median(v))

    hw = pd.read_parquet(P / "headway.parquet")
    bph = {(r.route_id, r.daytype, int(r.hour)): float(r.buses_per_hour) for r in hw.itertuples()}

    cr = pd.read_parquet(P / "crowding.parquet",
                         columns=["route_id", "seq", "daytype", "hour", "load", "load_lo", "load_hi",
                                  "seats", "capacity", "level", "confidence", "n"])
    crowd = {}
    for (rid, dt, h), g in cr.groupby(["route_id", "daytype", "hour"]):
        if rid not in routes:
            continue
        n = len(routes[rid].sched_tt)
        load = np.full(n, np.nan); lo = np.full(n, np.nan); hi = np.full(n, np.nan)
        lvl = np.full(n, None, dtype=object); conf = np.full(n, None, dtype=object)
        idx = g.seq.to_numpy(); ok = idx < n
        load[idx[ok]] = g.load.to_numpy()[ok]; lo[idx[ok]] = g.load_lo.to_numpy()[ok]
        hi[idx[ok]] = g.load_hi.to_numpy()[ok]
        lvl[idx[ok]] = g.level.to_numpy()[ok]; conf[idx[ok]] = g.confidence.to_numpy()[ok]
        crowd[(rid, dt, int(h))] = {"load": load, "lo": lo, "hi": hi, "level": lvl, "conf": conf,
                                    "seats": float(g.seats.iloc[0]), "capacity": float(g.capacity.iloc[0])}
    meta = json.loads((P / "model_meta.json").read_text())
    return Network(stops, routes, dict(stop_routes), dict(grid), tt, sf, bph, crowd, meta)


def load_network(rebuild=False) -> Network:
    if CACHE.exists() and not rebuild:
        newest = max(f.stat().st_mtime for f in P.glob("*.parquet"))
        if CACHE.stat().st_mtime > newest:
            with open(CACHE, "rb") as f:
                net = pickle.load(f)
            HOLIDAYS.update(net.meta.get("holidays", []))
            return net
    net = build_network()
    try:
        with open(CACHE, "wb") as f:
            pickle.dump(net, f, protocol=pickle.HIGHEST_PROTOCOL)
    except OSError:      # read-only deployments: just keep it in memory
        pass
    HOLIDAYS.update(net.meta.get("holidays", []))
    return net


class Planner:
    def __init__(self, net: Network):
        self.net = net
        self.stop_ll = {s.stop_id: (s.lat, s.lon) for s in net.stops.itertuples()}
        self.stop_name = dict(zip(net.stops.stop_id, net.stops.stop_name))
        self._nbr = {}

    # ------------------------------------------------------------------ geometry helpers
    def stops_near(self, lat, lon, radius):
        gy, gx = _cell(lat, lon)
        k = int(radius / 500) + 1
        out = []
        for dy in range(-k, k + 1):
            for dx in range(-k, k + 1):
                for sid in self.net.grid.get((gy + dy, gx + dx), ()):
                    slat, slon = self.stop_ll[sid]
                    d = hav(lat, lon, slat, slon)
                    if d <= radius:
                        out.append((d, sid))
        out.sort()
        return out

    def neighbours(self, sid):
        if sid not in self._nbr:
            lat, lon = self.stop_ll[sid]
            self._nbr[sid] = self.stops_near(lat, lon, MAX_TRANSFER_M)
        return self._nbr[sid]

    # ------------------------------------------------------------------ time-dependent lookups
    def _tt_segment(self, rid, seq, dt, h):
        arr = self.net.tt.get((rid, dt, h))
        if arr is not None and seq < len(arr) and np.isfinite(arr[seq]):
            return float(arr[seq]), "gps"
        f = self.net.speed_factor.get((rid, dt, h))
        if f is None:   # adjacent hour, else the route's typical factor (never borrow a peak hour)
            f = self.net.speed_factor.get((rid, dt, (h - 1) % 24)) or self.net.speed_factor.get((rid, dt, (h + 1) % 24))
        if f is None:
            f = self.net.speed_factor.get((rid, dt, "all"))
            if f is not None and (h >= 22 or h < 6):
                f = min(f, 1.0)      # roads are emptier at night than the daily typical
        return float(self.net.routes[rid].sched_tt[seq] * (f or 1.0)), ("gps_route" if f else "timetable")

    def ride(self, rid, a, b, t: datetime, dt):
        """Ride route rid from stop index a to b leaving at t. Returns seconds and per-segment info."""
        secs, segs = 0.0, []
        for s in range(a, b):
            cur = t + timedelta(seconds=secs)
            h = cur.hour
            x, src = self._tt_segment(rid, s, dt, h)
            segs.append((s, cur, x, src))
            secs += x
        return secs, segs

    def buses_per_hour(self, rid, dt, h):
        v = self.net.bph.get((rid, dt, h))
        return v if v is not None else 0.0

    def crowd_at(self, rid, seq, t: datetime, dt):
        """Load at a segment, linearly interpolated between hourly bins (centred on :30)."""
        x = t.hour + t.minute / 60 - 0.5
        h0 = math.floor(x) % 24; h1 = (h0 + 1) % 24; w = x - math.floor(x)
        vals = []
        for h, wt in ((h0, 1 - w), (h1, w)):
            c = self.net.crowd.get((rid, dt, h))
            if wt > 1e-9 and c is not None and np.isfinite(c["load"][seq]):
                vals.append((wt, c))
        if not vals:
            return None
        tw = sum(v[0] for v in vals)
        load = sum(wt * c["load"][seq] for wt, c in vals) / tw
        lo = sum(wt * np.nan_to_num(c["lo"][seq], nan=c["load"][seq]) for wt, c in vals) / tw
        hi = sum(wt * np.nan_to_num(c["hi"][seq], nan=c["load"][seq]) for wt, c in vals) / tw
        c = max(vals, key=lambda v: v[0])[1]
        seats, cap = c["seats"], c["capacity"]
        lvl = "seats" if load <= 0.85 * seats else ("standing" if load <= cap else "crowded")
        return {"load": load, "lo": lo, "hi": hi, "level": lvl, "confidence": c["conf"][seq],
                "seats": seats, "capacity": cap}

    # ------------------------------------------------------------------ legs and options
    def make_leg(self, rid, a, b, t_arrive_stop: datetime, dt):
        bph = self.buses_per_hour(rid, dt, t_arrive_stop.hour)
        if bph < 0.5:      # route effectively not running this hour
            return None
        wait = min(1800 / bph, MAX_WAIT_S)
        t_board = t_arrive_stop + timedelta(seconds=wait)
        secs, segs = self.ride(rid, a, b, t_board, dt)
        crowd, perceived_extra = [], 0.0
        for s, cur, x, _ in segs:
            cinfo = self.crowd_at(rid, s, cur, dt)
            lvl = cinfo["level"] if cinfo else None
            crowd.append(cinfo)
            perceived_extra += (CROWD_MULT[lvl] - 1.0) * x
        levels = [c["level"] for c in crowd if c]
        worst = max(levels, key=LEVEL_RANK.get) if levels else None
        share = {k: 0.0 for k in LEVEL_RANK}
        tot = sum(x for _, _, x, _ in segs) or 1
        for (s, cur, x, _), cinfo in zip(segs, crowd):
            if cinfo:
                share[cinfo["level"]] += x / tot
        confs = [c["confidence"] for c in crowd if c]
        conf = ("high" if confs and confs.count("high") / len(confs) >= 0.6 else
                "medium" if confs and (confs.count("high") + confs.count("medium")) / len(confs) >= 0.5 else "low")
        r = self.net.routes[rid]
        gps_share = sum(x for _, _, x, src in segs if src == "gps") / tot
        return {
            "type": "bus", "route_id": rid, "route": r.name, "route_desc": r.desc,
            "from_seq": a, "to_seq": b,
            "from_stop": self.stop_name[r.stop_ids[a]], "to_stop": self.stop_name[r.stop_ids[b]],
            "from_stop_id": r.stop_ids[a], "to_stop_id": r.stop_ids[b],
            "n_stops": b - a, "wait_s": wait, "ride_s": secs, "buses_per_hour": bph,
            "board_time": t_board, "alight_time": t_board + timedelta(seconds=secs),
            "crowding": {"worst": worst, "worst_label": LEVEL_LABEL.get(worst, "No data"),
                         "share": share, "confidence": conf,
                         "peak_load": max((c["load"] for c in crowd if c), default=None),
                         "capacity": crowd[0]["capacity"] if crowd and crowd[0] else None,
                         "seats": crowd[0]["seats"] if crowd and crowd[0] else None,
                         "segments": [{"seq": s, "time": cur.strftime("%H:%M"), "tt_s": round(x),
                                       "level": c["level"] if c else None,
                                       "load": round(c["load"], 1) if c else None,
                                       "lo": round(c["lo"], 1) if c else None,
                                       "hi": round(c["hi"], 1) if c else None}
                                      for (s, cur, x, _), c in zip(segs, crowd)]},
            "perceived_extra_s": perceived_extra,
            "time_source_gps_share": gps_share,
        }

    def plan(self, o_lat, o_lon, d_lat, d_lon, depart: datetime, comfort=0.5, max_options=3):
        dt = daytype_of(depart)
        orig = self.stops_near(o_lat, o_lon, MAX_ACCESS_M)[:40]
        dest = self.stops_near(d_lat, d_lon, MAX_ACCESS_M)[:40]
        if not orig or not dest:
            return []
        direct_walk = hav(o_lat, o_lon, d_lat, d_lon) * WALK_DETOUR / WALK_MS
        walk_o = {sid: d * WALK_DETOUR / WALK_MS for d, sid in orig}
        walk_d = {sid: d * WALK_DETOUR / WALK_MS for d, sid in dest}

        # best origin index per route, best dest index per route
        o_routes = {}
        for sid, w in walk_o.items():
            for rid, seq in self.net.stop_routes.get(sid, ()):
                if rid not in o_routes or w < o_routes[rid][2]:
                    o_routes[rid] = (seq, sid, w)
        d_by_route = defaultdict(list)
        for sid, w in walk_d.items():
            for rid, seq in self.net.stop_routes.get(sid, ()):
                d_by_route[rid].append((seq, sid, w))

        cands = []
        # ---- direct
        for rid, (a, osid, wo) in o_routes.items():
            best = None
            for b, dsid, wd in d_by_route.get(rid, ()):
                if b > a:
                    est = self.net.routes[rid].sched_tt[a:b].sum() + wd
                    if best is None or est < best[0]:
                        best = (est, b, dsid, wd)
            if best:
                cands.append(("direct", [(rid, a, best[1])], wo, best[3], []))

        # ---- one transfer: route A from origin, route B to destination
        b_index = defaultdict(list)   # stop_id -> [(rid_B, seq_y, b_dest, wd)]
        for rid, lst in d_by_route.items():
            bmax = max(lst, key=lambda x: x[0])
            for y_seq, y_sid in enumerate(self.net.routes[rid].stop_ids):
                good = [x for x in lst if x[0] > y_seq]
                if good:
                    b, dsid, wd = min(good, key=lambda x: self.net.routes[rid].sched_tt[y_seq:x[0]].sum() + x[2])
                    b_index[y_sid].append((rid, y_seq, b, wd))
        best_pair = {}
        direct_routes = {c[1][0][0] for c in cands}
        for ra, (a, osid, wo) in o_routes.items():
            ra_data = self.net.routes[ra]
            cum = np.concatenate([[0], np.cumsum(ra_data.sched_tt)])
            for x_seq in range(a + 1, len(ra_data.stop_ids)):
                x_sid = ra_data.stop_ids[x_seq]
                for dxy, y_sid in self.neighbours(x_sid):
                    for rb, y_seq, b, wd in b_index.get(y_sid, ()):
                        if rb == ra or rb in direct_routes and ra in direct_routes:
                            continue
                        rb_data = self.net.routes[rb]
                        est = (wo + cum[x_seq] - cum[a] + dxy * WALK_DETOUR / WALK_MS + TRANSFER_PENALTY_S
                               + rb_data.sched_tt[y_seq:b].sum() + wd)
                        key = (ra, rb)
                        if key not in best_pair or est < best_pair[key][0]:
                            best_pair[key] = (est, [(ra, a, x_seq), (rb, y_seq, b)], wo, wd, [dxy])
        transfers = sorted(best_pair.values(), key=lambda v: v[0])[:40]
        cands += [("transfer", v[1], v[2], v[3], v[4]) for v in transfers]
        # keep the 60 most promising by schedule estimate before the full time-dependent evaluation
        cands.sort(key=lambda c: c[2] + c[3] + sum(self.net.routes[r].sched_tt[a:b].sum() for r, a, b in c[1]))
        options = []
        for kind, legs, wo, wd, xfer in cands[:60]:
            opt = self.evaluate(legs, wo, wd, xfer, depart, dt)
            if opt:
                options.append(opt)
        return self.rank(options, comfort, max_options, direct_walk, depart)

    def evaluate(self, legs, wo, wd, xfer, depart, dt):
        t = depart + timedelta(seconds=wo)
        out_legs = [{"type": "walk", "to": None, "duration_s": wo}]
        perceived = wo
        for i, (rid, a, b) in enumerate(legs):
            if i > 0:
                w = xfer[i - 1] * WALK_DETOUR / WALK_MS
                out_legs.append({"type": "walk", "duration_s": w, "transfer": True})
                t += timedelta(seconds=w)
                perceived += w + TRANSFER_PENALTY_S
            leg = self.make_leg(rid, a, b, t, dt)
            if leg is None:
                return None
            out_legs.append(leg)
            t = leg["alight_time"]
            perceived += leg["wait_s"] * 1.5 + leg["ride_s"]       # waiting feels slower than riding
        out_legs.append({"type": "walk", "duration_s": wd})
        t += timedelta(seconds=wd)
        bus = [l for l in out_legs if l["type"] == "bus"]
        out_legs[0]["to"] = bus[0]["from_stop"]
        total = (t - depart).total_seconds()
        crowd_extra = sum(l["perceived_extra_s"] for l in bus)
        worst = max((l["crowding"]["worst"] for l in bus if l["crowding"]["worst"]), key=LEVEL_RANK.get, default=None)
        return {"legs": out_legs, "depart": depart, "arrive": t, "total_s": total,
                "perceived_base_s": perceived, "crowd_extra_s": crowd_extra,
                "transfers": len(bus) - 1, "worst_level": worst,
                "routes": [l["route"] for l in bus], "key": tuple((l["route_id"]) for l in bus),
                "walk_s": sum(l["duration_s"] for l in out_legs if l["type"] == "walk"),
                "confidence": min((l["crowding"]["confidence"] for l in bus),
                                  key=["low", "medium", "high"].index)}

    def rank(self, options, comfort, k, direct_walk, depart):
        if not options:
            return []
        for o in options:
            o["score"] = o["perceived_base_s"] + comfort * o["crowd_extra_s"]
        fastest = min(o["total_s"] for o in options)
        options = [o for o in options if o["total_s"] <= max(2.0 * fastest, fastest + 1800)]
        options.sort(key=lambda o: o["score"])
        chosen, seen_routes = [], set()
        for o in options:
            if o["key"] in seen_routes:
                continue
            # skip options that are near-duplicates (same first route and same last route)
            if any(c["key"][0] == o["key"][0] and c["key"][-1] == o["key"][-1] for c in chosen):
                continue
            chosen.append(o); seen_routes.add(o["key"])
            if len(chosen) == k:
                break
        chosen[0]["tags"] = ["Best match"]
        f = min(chosen, key=lambda o: o["total_s"]); f.setdefault("tags", []).append("Fastest")
        comf = min(chosen, key=lambda o: (LEVEL_RANK.get(o["worst_level"], 1), o["crowd_extra_s"], o["total_s"]))
        comf.setdefault("tags", []).append("Most comfortable")
        for o in chosen:
            o["tags"] = list(dict.fromkeys(o.get("tags", [])))
        return chosen

    # ------------------------------------------------------------------ extras shown in the UI
    def quiet_hour_time(self, opt, dt):
        """Same option at the quietest hour of the day (minimum total time 5:00-23:00)."""
        best = None
        for h in range(5, 23):
            d = opt["depart"].replace(hour=h, minute=0)
            tot, ok = 0.0, True
            t = d
            for l in opt["legs"]:
                if l["type"] == "walk":
                    t += timedelta(seconds=l["duration_s"]); continue
                bph = self.buses_per_hour(l["route_id"], dt, t.hour)
                if bph < 0.5:
                    ok = False; break
                wait = min(1800 / bph, MAX_WAIT_S)
                secs, _ = self.ride(l["route_id"], l["from_seq"], l["to_seq"], t + timedelta(seconds=wait), dt)
                t += timedelta(seconds=wait + secs)
            if ok:
                tot = (t - d).total_seconds()
                if best is None or tot < best[0]:
                    best = (tot, h)
        return best

    def later_departures(self, opt, dt, minutes=(10, 20, 30)):
        out = []
        for m in minutes:
            d2 = opt["depart"] + timedelta(minutes=m)
            legs, t, worst = [], d2, None
            ok = True
            for l in opt["legs"]:
                if l["type"] == "walk":
                    t += timedelta(seconds=l["duration_s"]); continue
                leg = self.make_leg(l["route_id"], l["from_seq"], l["to_seq"], t, dt)
                if leg is None:
                    ok = False; break
                t = leg["alight_time"]
                w = leg["crowding"]["worst"]
                if w and (worst is None or LEVEL_RANK[w] > LEVEL_RANK[worst]):
                    worst = w
            if ok:
                out.append({"minutes_later": m, "depart": d2.strftime("%H:%M"), "arrive": t.strftime("%H:%M"),
                            "worst_level": worst, "worst_label": LEVEL_LABEL.get(worst, "No data")})
        return out
