"""Build a static (serverless) copy of the app in deploy/static/.

The web app is unchanged. A small shim (static-api.js) answers its /api/* requests from JSON files
produced here, so the site can be hosted for free (Hugging Face static Space, GitHub Pages, any CDN).
Limits of the static copy: the planner covers a fixed set of example trips, times snap to a few
departure times, and the comfort slider snaps to 0 / 0.5 / 1.

Usage (from the project root, with data/processed/ built):  python tools/export_static.py
"""
import json
import re
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app import main  # noqa: E402  (loads the planner and tables)

OUT = ROOT / "deploy" / "static"
DATA = OUT / "data"

PLACES = {   # key: (query resolved by the app's place search, aliases a visitor might type)
    "cp": ("Connaught Place", ["connaught place", "connaught", "cp", "shivaji stadium", "rajiv chowk", "super bazar"]),
    "anand_vihar": ("Anand Vihar ISBT", ["anand vihar"]),
    "kashmere_gate": ("Kashmere Gate", ["kashmere gate", "kashmiri gate"]),
    "nehru_place": ("Nehru Place", ["nehru place"]),
    "badarpur": ("Badarpur Border", ["badarpur"]),
    "mori_gate": ("Mori Gate Terminal", ["mori gate"]),
    "sonia_vihar": ("Sonia Vihar", ["sonia vihar"]),
    "inderlok": ("Inderlok Metro Station", ["inderlok"]),
    "najafgarh": ("Najafgarh", ["najafgarh"]),
    "nangloi": ("Nangloi", ["nangloi"]),
    "azadpur": ("Azadpur Terminal", ["azadpur"]),
    "rohini": ("Rohini Sector 22", ["rohini"]),
    "dwarka": ("Dwarka Sector 21", ["dwarka"]),
    "noida": ("Noida Sector 37", ["noida"]),
    "mehrauli": ("Mehrauli Terminal", ["mehrauli"]),
    "aiims": ("AIIMS", ["aiims"]),
    "rajouri": ("Rajouri Garden", ["rajouri"]),
    "lajpat": ("Lajpat Nagar", ["lajpat"]),
    "old_delhi": ("Old Delhi Railway Station", ["old delhi"]),
    "uttam_nagar": ("Uttam Nagar", ["uttam nagar"]),
}
PAIRS = [("cp", "anand_vihar"), ("kashmere_gate", "nehru_place"), ("badarpur", "mori_gate"),
         ("sonia_vihar", "mori_gate"), ("najafgarh", "inderlok"), ("nangloi", "azadpur"),
         ("rohini", "azadpur"), ("dwarka", "cp"), ("noida", "badarpur"), ("mehrauli", "kashmere_gate"),
         ("rajouri", "aiims"), ("lajpat", "old_delhi"), ("uttam_nagar", "cp")]
TRIPS = PAIRS + [(b, a) for a, b in PAIRS]
DATES = {"weekday": "2026-10-27", "saturday": "2026-10-31", "sunday": "2026-10-25"}
TIMES = ["08:30", "13:00", "18:00", "21:00"]
COMFORTS = [0.0, 0.5, 1.0]
HOURS = list(range(5, 24))
LV = {"seats": 0, "standing": 1, "crowded": 2, None: -1}


def dump(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(main.clean(obj), separators=(",", ":")))


def rnd(coords, nd=5):
    return [[round(x, nd), round(y, nd)] for x, y in coords]


if OUT.exists():
    shutil.rmtree(OUT)
DATA.mkdir(parents=True)
t0 = time.time()

# ---------------------------------------------------------------- operator view
dump(DATA / "meta.json", main.meta())
route_ids = set()
geom_index, geoms = {}, []
for dt in DATES:
    dump(DATA / f"hourly_{dt}.json", main.operator_hourly(dt))
    tops = {}
    for h in HOURS:
        top = main.operator_top(daytype=dt, hour=h, n=20)
        tops[str(h)] = top
        route_ids.update(r["route_id"] for r in top)
        rows = []
        for f in main.operator_network(daytype=dt, hour=h):
            key = json.dumps(rnd(f["c"]))
            if key not in geom_index:
                geom_index[key] = len(geoms)
                geoms.append(json.loads(key))
            rows.append([geom_index[key], LV[f["l"]], f["x"], f["b"], f["nr"]])
        dump(DATA / f"net_{dt}_{h}.json", rows)
    dump(DATA / f"top_{dt}.json", tops)
dump(DATA / "netgeom.json", geoms)
print(f"operator: {len(geoms)} road stretches, {len(route_ids)} routes in top lists ({time.time()-t0:.0f}s)", flush=True)

# route heatmaps for every route that appears in a top list
for rid in sorted(route_ids):
    base = None
    by_day = {}
    for dt in DATES:
        d = main.route_detail(rid, daytype=dt)
        if base is None:
            base = {k: d[k] for k in ("route_id", "route", "desc", "seats", "capacity", "stops", "hours")}
            base["segments"] = [rnd(s) for s in d["segments"]]
        by_day[dt] = {"load": [[None if v is None else round(v) for v in row] for row in d["load"]],
                      "level": [[LV[x] for x in row] for row in d["level"]],
                      "seats": d["seats"], "capacity": d["capacity"]}
    base["by_day"] = by_day
    dump(DATA / "route" / f"{rid}.json", base)
print(f"routes done ({time.time()-t0:.0f}s)", flush=True)

# ---------------------------------------------------------------- example trips
labels = {}
for key, (q, aliases) in PLACES.items():
    lat, lon, label = main.parse_point(q)
    labels[key] = {"key": key, "label": label, "short": q, "lat": lat, "lon": lon, "aliases": aliases}
n_done = 0
for a, b in TRIPS:
    results, geom = {}, {}
    for dt, date in DATES.items():
        for tm in TIMES:
            for cf in COMFORTS:
                res = main.journeys(from_=labels[a]["label"], to=labels[b]["label"],
                                    depart=f"{date}T{tm}", comfort=cf, options=3)
                for o in res["options"]:
                    for leg in o["legs"]:
                        if leg.get("type") == "bus":
                            gk = f'{leg["route_id"]}:{leg["from_seq"]}:{leg["to_seq"]}'
                            geom.setdefault(gk, rnd(leg["geometry"]))
                            leg["geometry"] = gk
                results[f"{dt}|{tm}|{cf:g}"] = res
                n_done += 1
    dump(DATA / "trips" / f"{a}__{b}.json", {"results": results, "geom": geom})
    print(f"  {a} -> {b}: {len(results)} results ({time.time()-t0:.0f}s)", flush=True)
dump(DATA / "trips_index.json", {"places": list(labels.values()), "trips": TRIPS, "dates": DATES,
                                  "times": TIMES, "comforts": COMFORTS})

# ---------------------------------------------------------------- site files
for f in ("app.js", "style.css"):
    shutil.copy(ROOT / "web" / f, OUT / f)
shutil.copy(ROOT / "tools" / "static-api.js", OUT / "static-api.js")
html = (ROOT / "web" / "index.html").read_text()
html = re.sub(r'(href|src)="/static/', r'\1="', html)
html = html.replace('<script src="app.js', '<script src="static-api.js"></script>\n<script src="app.js', 1)
(OUT / "index.html").write_text(html)
(OUT / "README.md").write_text("""---
title: Delhi Bus Crowding Planner
emoji: 🚌
colorFrom: green
colorTo: red
sdk: static
pinned: false
---

Static demo of a crowding-aware bus journey planner for Delhi (Delhi Transport Stack hackathon,
Problem 2). Crowding is estimated from October 2026 e-tickets and bus GPS. This copy covers a set of
example trips; the full app answers any trip.
""")
size = sum(p.stat().st_size for p in OUT.rglob("*") if p.is_file())
print(f"static site: {OUT} ({size/1e6:.1f} MB, {n_done} planner results, {time.time()-t0:.0f}s)")
