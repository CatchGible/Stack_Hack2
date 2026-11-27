"""FastAPI service: journey planner with crowding + operator views.

Run:  uvicorn app.main:app --port 8000      (from the project root)
Docs: http://localhost:8000/docs
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from functools import lru_cache
from pathlib import Path

import numpy as np
import pandas as pd
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from rapidfuzz import fuzz, process

from .planner import Planner, load_network, daytype_of, LEVEL_LABEL, hav

ROOT = Path(__file__).resolve().parents[1]
P = ROOT / "data" / "processed"
WEB = ROOT / "web"

app = FastAPI(title="Delhi Bus Crowding-aware Journey Planner",
              description="Crowding estimated from October 2026 e-tickets + bus GPS. "
                          "Travel times from GPS. See docs/technical_note.md.")

NET = load_network()
PLANNER = Planner(NET)
SEG = pd.read_parquet(P / "route_segments.parquet").set_index(["route_id", "seq"])["coords_lonlat"].to_dict()
ROUTES = pd.read_parquet(P / "routes.parquet").set_index("route_id")
ROUTE_HOUR = pd.read_parquet(P / "route_hour.parquet")
CROWD = pd.read_parquet(P / "crowding.parquet")
RS = pd.read_parquet(P / "route_stops.parquet")

def _build_places():
    """Stop search index: one entry per stop name *per place* (same-named stops >1.5 km apart are
    different places, e.g. two 'Super Bazar' stops). Duplicated names get a 'near X' hint."""
    st = NET.stops.copy()
    st["key"] = st.stop_name.str.strip().str.lower()
    n_routes = pd.Series({s: len(v) for s, v in NET.stop_routes.items()})
    st["n_routes"] = st.stop_id.map(n_routes).fillna(0)
    rows = []
    for key, g in st.groupby("key"):
        clusters = []
        for r in g.itertuples():
            for cl in clusters:
                if hav(r.lat, r.lon, cl["lat"], cl["lon"]) < 1500:
                    cl["pts"].append((r.lat, r.lon)); break
            else:
                clusters.append({"lat": r.lat, "lon": r.lon, "pts": [(r.lat, r.lon)], "name": r.stop_name,
                                 "routes": r.n_routes})
        for cl in clusters:
            lat = float(np.mean([p[0] for p in cl["pts"]])); lon = float(np.mean([p[1] for p in cl["pts"]]))
            rows.append({"key": key, "name": cl["name"], "lat": lat, "lon": lon, "dup": len(clusters) > 1})
    pl = pd.DataFrame(rows)
    major = st[st.n_routes >= st.n_routes.quantile(0.95)].drop_duplicates("key")
    hints = []
    for r in pl.itertuples():
        if not r.dup:
            hints.append(r.name); continue
        cand = major[major.key != r.key]
        d = np.hypot((cand.lat - r.lat) * 111320, (cand.lon - r.lon) * 97700)
        hints.append(f"{r.name} (near {cand.stop_name.iloc[int(np.argmin(d))]})")
    pl["label"] = hints
    pl["search"] = pl.label.map(norm_place)
    return pl




def seg_coords(rid, a, b):
    pts = []
    for s in range(a, b):
        c = SEG.get((rid, s))
        if c:
            xy = json.loads(c)
            pts.extend(xy if not pts else xy[1:])
    return pts


_NUM = re.compile(r"\d+")
_ABBR = {"sec": "sector", "sect": "sector", "xing": "crossing", "bdr": "border", "ext": "extension",
         "extn": "extension", "ngr": "nagar", "mkt": "market", "rly": "railway", "stn": "station",
         "ph": "phase", "t": "terminal", "vill": "village", "hosp": "hospital", "opp": "opposite"}


def norm_place(s: str) -> str:
    s = re.sub(r"x-ing", "xing", s.lower())
    s = re.sub(r"[^a-z0-9]+", " ", s)
    s = re.sub(r"(\d+)", r" \1 ", s)
    return " ".join(_ABBR.get(w, w) for w in s.split())


def place_score(q, cand, **kw):
    sc = fuzz.WRatio(q, cand)
    qn = set(_NUM.findall(q))
    if qn:
        cn = set(_NUM.findall(cand))
        sc -= 0 if qn <= cn else 35
    return sc


def search_places(q, limit=8):
    return process.extract(norm_place(q), PLACE_KEYS, scorer=place_score, limit=limit)


PLACES = _build_places()
PLACE_KEYS = PLACES.search.tolist()


def clean(o):
    """Make a response JSON-safe: numpy scalars -> python, NaN/inf -> None."""
    if isinstance(o, dict):
        return {k: clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [clean(v) for v in o]
    if isinstance(o, (np.floating, float)):
        return float(o) if np.isfinite(o) else None
    if isinstance(o, np.integer):
        return int(o)
    if isinstance(o, np.bool_):
        return bool(o)
    return o


def parse_point(s: str):
    m = re.match(r"^\s*(-?\d+(\.\d+)?)\s*,\s*(-?\d+(\.\d+)?)\s*$", s or "")
    if m:
        return float(m.group(1)), float(m.group(3)), f"{float(m.group(1)):.5f}, {float(m.group(3)):.5f}"
    hits = search_places(s, 1)
    hit = hits[0] if hits else None
    if not hit or hit[1] < 70:
        raise HTTPException(404, f"Place not found: {s!r}. Use a bus stop name or 'lat,lon'.")
    r = PLACES.iloc[hit[2]]
    return float(r.lat), float(r.lon), r["label"]


def fmt_leg(l):
    if l["type"] == "walk":
        return {k: (round(v) if isinstance(v, float) else v) for k, v in l.items()}
    out = {k: v for k, v in l.items() if k not in ("board_time", "alight_time", "perceived_extra_s")}
    out["board_time"] = l["board_time"].strftime("%H:%M")
    out["alight_time"] = l["alight_time"].strftime("%H:%M")
    out["wait_s"] = round(l["wait_s"]); out["ride_s"] = round(l["ride_s"])
    out["geometry"] = seg_coords(l["route_id"], l["from_seq"], l["to_seq"])
    c = out["crowding"]
    c["share"] = {k: round(v, 2) for k, v in c["share"].items()}
    if c["peak_load"] is not None:
        c["peak_load"] = round(c["peak_load"])
    return out


@app.get("/api/places")
def places(q: str = Query(..., min_length=2), limit: int = 8):
    hits = search_places(q, limit)
    return [{"name": PLACES.iloc[i]["label"], "lat": PLACES.iloc[i].lat, "lon": PLACES.iloc[i].lon, "score": s}
            for _, s, i in hits if s >= 60]


@app.get("/api/journeys")
def journeys(
    from_: str = Query(..., alias="from", description="Stop name or 'lat,lon'"),
    to: str = Query(..., description="Stop name or 'lat,lon'"),
    depart: str = Query(None, description="ISO time, e.g. 2026-10-27T18:00 (default: now)"),
    comfort: float = Query(0.5, ge=0, le=1, description="0 = fastest, 1 = most comfortable"),
    options: int = Query(3, ge=1, le=5),
):
    o_lat, o_lon, o_name = parse_point(from_)
    d_lat, d_lon, d_name = parse_point(to)
    dep = datetime.fromisoformat(depart) if depart else datetime.now().replace(second=0, microsecond=0)
    dt = daytype_of(dep)
    opts = PLANNER.plan(o_lat, o_lon, d_lat, d_lon, dep, comfort=comfort, max_options=options)
    result = []
    for o in opts:
        quiet = PLANNER.quiet_hour_time(o, dt)
        later = PLANNER.later_departures(o, dt)
        result.append({
            "tags": o.get("tags", []),
            "depart": o["depart"].strftime("%H:%M"), "arrive": o["arrive"].strftime("%H:%M"),
            "total_min": round(o["total_s"] / 60), "walk_min": round(o["walk_s"] / 60),
            "transfers": o["transfers"], "routes": o["routes"],
            "crowding": o["worst_level"], "crowding_label": LEVEL_LABEL.get(o["worst_level"], "No data"),
            "confidence": o["confidence"],
            "perceived_min": round(o["score"] / 60),
            "quiet_hour": {"hour": quiet[1], "total_min": round(quiet[0] / 60)} if quiet else None,
            "later": later,
            "legs": [fmt_leg(l) for l in o["legs"]],
        })
    return clean({"from": {"name": o_name, "lat": o_lat, "lon": o_lon},
                  "to": {"name": d_name, "lat": d_lat, "lon": d_lon},
                  "depart": dep.isoformat(), "daytype": dt, "comfort": comfort, "options": result})


@app.get("/api/routes")
def routes(q: str = ""):
    r = ROUTES.reset_index()[["route_id", "route_name", "route_desc"]]
    if q:
        r = r[r.route_name.str.contains(q, case=False, regex=False) | r.route_desc.fillna("").str.contains(q, case=False, regex=False)]
    return r.head(50).to_dict("records")


@app.get("/api/route/{route_id}")
def route_detail(route_id: str, daytype: str = "weekday"):
    if route_id not in ROUTES.index:
        raise HTTPException(404, "unknown route")
    stops = RS[RS.route_id == route_id].sort_values("seq")
    cr = CROWD[(CROWD.route_id == route_id) & (CROWD.daytype == daytype)]
    hours = list(range(5, 24))
    mat = np.full((len(hours), max(len(stops) - 1, 1)), np.nan)
    lvl = [[None] * mat.shape[1] for _ in hours]
    for r in cr.itertuples():
        if r.hour in hours and r.seq < mat.shape[1]:
            mat[hours.index(r.hour), r.seq] = r.load
            lvl[hours.index(r.hour)][r.seq] = r.level
    rr = ROUTES.loc[route_id]
    cap = float(cr.capacity.iloc[0]) if len(cr) else None
    seats = float(cr.seats.iloc[0]) if len(cr) else None
    return {"route_id": route_id, "route": rr.route_name, "desc": rr.route_desc, "daytype": daytype,
            "seats": seats, "capacity": cap,
            "stops": [{"seq": int(s.seq), "name": s.stop_name, "lat": s.lat, "lon": s.lon} for s in stops.itertuples()],
            "hours": hours,
            "load": [[None if not np.isfinite(v) else round(float(v), 1) for v in row] for row in mat],
            "level": lvl,
            "segments": [seg_coords(route_id, i, i + 1) for i in range(len(stops) - 1)]}


@app.get("/api/operator/top")
def operator_top(daytype: str = "weekday", hour: int = Query(18, ge=0, le=23), n: int = 25):
    rh = ROUTE_HOUR[(ROUTE_HOUR.daytype == daytype) & (ROUTE_HOUR.hour == hour)].copy()
    rh = rh.merge(ROUTES[["route_name", "route_desc"]], left_on="route_id", right_index=True)
    rh = rh.sort_values(["excess", "peak_load"], ascending=False).head(n)
    names = RS.set_index(["route_id", "seq"]).stop_name
    out = []
    for r in rh.itertuples():
        out.append({"route_id": r.route_id, "route": r.route_name, "desc": r.route_desc,
                    "peak_load": round(float(r.peak_load)), "capacity": round(float(r.capacity)),
                    "seats": round(float(r.seats)),
                    "peak_from": names.get((r.route_id, int(r.peak_seq))), "peak_to": names.get((r.route_id, int(r.peak_seq) + 1)),
                    "buses_per_hour": round(float(r.buses_per_day), 1), "extra_buses": int(r.extra_buses),
                    "riders_over_capacity": round(float(r.excess)), "level": r.level,
                    "capped": bool(getattr(r, "capped", False)),
                    "confidence": r.confidence})
    return out


@app.get("/api/operator/hourly")
def operator_hourly(daytype: str = "weekday"):
    """System-wide picture by hour: share of bus-stop passes at each crowding level."""
    c = CROWD[CROWD.daytype == daytype]
    g = c.groupby(["hour", "level"]).E.sum().unstack(fill_value=0)
    tot = g.sum(1)
    return {"hours": g.index.tolist(),
            "share": {lvl: (g[lvl] / tot).round(3).tolist() if lvl in g else [0] * len(g) for lvl in ["seats", "standing", "crowded"]},
            "bus_passes": tot.round().tolist()}


_IDS = RS[["route_id", "seq", "stop_id"]]
_PAIRS = _IDS.merge(_IDS.assign(seq=_IDS.seq - 1).rename(columns={"stop_id": "stop_b"}), on=["route_id", "seq"])
_NDAYS = pd.Series(NET.meta["day_types"]).value_counts().to_dict()


@lru_cache(maxsize=64)
def _network(daytype, hour):
    """One line per road stretch (stop pair): bus-weighted average load over all routes using it."""
    c = CROWD[(CROWD.daytype == daytype) & (CROWD.hour == hour)].merge(_PAIRS, on=["route_id", "seq"])
    c = c.assign(wl=c.load * c.E, ws=c.seats * c.E, wc=c.capacity * c.E)
    g = c.groupby(["stop_id", "stop_b"]).agg(wl=("wl", "sum"), ws=("ws", "sum"), wc=("wc", "sum"), E=("E", "sum"),
                                              route_id=("route_id", "first"), seq=("seq", "first"),
                                              n_routes=("route_id", "nunique"), n=("n", "sum")).reset_index()
    g["load"], g["seats"], g["cap"] = g.wl / g.E, g.ws / g.E, g.wc / g.E
    g["level"] = np.select([g.load <= 0.85 * g.seats, g.load <= g.cap], ["seats", "standing"], "crowded")
    g["bph"] = g.E / _NDAYS.get(daytype, 1)
    g = g[g.level != "seats"].sort_values("load", ascending=False).head(8000)
    feats = []
    for r in g.itertuples():
        coords = seg_coords(r.route_id, r.seq, r.seq + 1)
        if len(coords) > 12:
            coords = coords[:: max(1, len(coords) // 10)] + [coords[-1]]
        feats.append({"c": coords, "l": r.level, "x": round(float(r.load)), "b": round(float(r.bph), 1),
                      "nr": int(r.n_routes)})
    return feats


@app.get("/api/operator/network")
def operator_network(daytype: str = "weekday", hour: int = Query(18, ge=0, le=23)):
    """Road stretches where the typical bus is standing-room or crowded at this hour."""
    return _network(daytype, hour)


@app.get("/api/meta")
def meta():
    return NET.meta


app.mount("/static", StaticFiles(directory=WEB), name="static")


@app.get("/")
def index():
    return FileResponse(WEB / "index.html")
