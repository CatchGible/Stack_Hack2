"""Step 3: clean tickets, resolve route, and map ticket stop names to positions on the route.

Stop matching works on unique (route, ticket stop name) pairs, using two kinds of evidence:
  1. Name similarity to the route's GTFS stops (after normalising abbreviations).
  2. GPS evidence: for tickets with a vehicle number, the bus's GPS position when the ticket
     was sold. The nearest stop on the route to that position, aggregated over many tickets
     with the same boarding-stop name, tells us which GTFS stop that name means.
The learned name -> stop dictionary applies to alighting names too.

Output: data/processed/tickets_clean.parquet and match diagnostics in stop_name_map.parquet.
"""
import re
import glob
import numpy as np
import pandas as pd
from rapidfuzz import fuzz
from common import OUT, GPS_OUT, con

c = con()
t = c.sql(f"SELECT * FROM '{OUT}/tickets_raw.parquet'").df()
routes = pd.read_parquet(OUT / "routes.parquet")
rs = pd.read_parquet(OUT / "route_stops.parquet")
name_to_rid = dict(zip(routes.route_name.str.upper(), routes.route_id))

gps_files = sorted(glob.glob(str(GPS_OUT / "ticketgps_*.parquet")))
if gps_files:
    g = c.sql(f"SELECT * FROM read_parquet({gps_files})").df()
    t = t.merge(g, on="ticket_id", how="left")
else:
    for col in ["gps_route_id", "gps_trip_id", "lat", "lon", "gap_before_s", "gap_after_s"]:
        t[col] = np.nan
print(f"tickets={len(t):,} with GPS link={t.gps_route_id.notna().sum():,} (days with GPS: {len(gps_files)})")

# ---------------------------------------------------------------- route resolution
def resolve_route(name: str):
    if not isinstance(name, str):
        return None, "none"
    n = name.strip().upper()
    if n in name_to_rid:
        return name_to_rid[n], "exact"
    m = re.match(r"^(.*?)(UP|DOWN)(\d+)$", n)          # e.g. 522BDOWN2 -> 522BDOWN
    if m and (m.group(1) + m.group(2)) in name_to_rid:
        return name_to_rid[m.group(1) + m.group(2)], "strip_suffix"
    m = re.match(r"^(.*?)(UP|DOWN)\d*$", n)              # e.g. 567BSTLUP -> 567BSTL-GHD-IIUP
    if m:
        base, d = m.group(1), m.group(2)
        cands = [k for k in name_to_rid if k.startswith(base) and re.search(d + r"\d*$", k)
                 and not k.startswith(base + "A") and not k.startswith(base + "B")]
        if len(cands) == 1:
            return name_to_rid[cands[0]], "prefix"
    return None, "unmatched"

uniq = pd.Series(t.route.unique())
res = {r: resolve_route(r) for r in uniq}
t["route_id"] = t.route.map(lambda r: res[r][0])
t["route_method"] = t.route.map(lambda r: res[r][1])
# GPS says which route the bus was actually running. Use it when the ticket's route is unknown.
gps_ok = t.gps_route_id.notna() & (t.gap_before_s.abs() <= 120)
fill = t.route_id.isna() & gps_ok & t.gps_route_id.isin(set(routes.route_id))
t.loc[fill, "route_id"] = t.loc[fill, "gps_route_id"]
t.loc[fill, "route_method"] = "gps"
agree = (t.route_id == t.gps_route_id)[gps_ok & ~fill]
print("route methods:", t.route_method.value_counts().to_dict())
print(f"ticket route == GPS route (linked tickets): {agree.mean():.1%}")

# ---------------------------------------------------------------- stop-name normalisation
ABBR = {
    "xing": "crossing", "x ing": "crossing", "crossin": "crossing", "bdr": "border", "sec": "sector",
    "sect": "sector", "secto": "sector", "extn": "extension", "ext": "extension", "ngr": "nagar",
    "mkt": "market", "rly": "railway", "stn": "station", "opp": "opposite", "ph": "phase",
    "vill": "village", "hosp": "hospital", "t": "terminal", "term": "terminal", "terminl": "terminal",
    "choki": "chowki", "chowky": "chowki", "staion": "station", "stand": "stand", "no": "",
    "gt": "gate", "rd": "road", "mrg": "marg", "mor": "more", "pkt": "pocket", "blk": "block",
    "enclv": "enclave", "encl": "enclave", "colony": "colony", "col": "colony", "apts": "apartments",
    "dda": "dda", "isbt": "isbt", "metro": "metro", "st": "station",
}

def norm(s: str) -> str:
    s = (s or "").lower().replace("&", " and ")
    s = re.sub(r"x-ing", "xing", s)
    s = re.sub(r"[^a-z0-9]+", " ", s)
    s = re.sub(r"(\d+)", r" \1 ", s)
    toks = [ABBR.get(w, w) for w in s.split()]
    return " ".join(w for w in toks if w)

def score(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    na, nb = a.replace(" ", ""), b.replace(" ", "")
    return max(fuzz.token_sort_ratio(a, b), fuzz.ratio(na, nb),
               0.92 * fuzz.token_set_ratio(a, b), 0.9 * fuzz.partial_ratio(na, nb) if min(len(na), len(nb)) >= 6 else 0)

rs["nname"] = rs.stop_name.map(norm)
route_stop_lists = {rid: (g.seq.to_numpy(), g.nname.tolist(), g.lat.to_numpy(), g.lon.to_numpy())
                    for rid, g in rs.groupby("route_id")}

# ---------------------------------------------------------------- GPS evidence for boarding names
ev = t[gps_ok & t.route_id.notna() & (t.route_id == t.gps_route_id)][["route_id", "start_stop_name", "lat", "lon"]]
ev_rows = []
for rid, g in ev.groupby("route_id"):
    if rid not in route_stop_lists:
        continue
    seqs, _, slat, slon = route_stop_lists[rid]
    dy = (g.lat.to_numpy()[:, None] - slat[None, :]) * 111320
    dx = (g.lon.to_numpy()[:, None] - slon[None, :]) * 111320 * np.cos(np.radians(28.6))
    d = np.hypot(dx, dy)
    k = d.argmin(1)
    ev_rows.append(pd.DataFrame({"route_id": rid, "name": g.start_stop_name.to_numpy(),
                                 "gps_seq": seqs[k], "gps_d": d[np.arange(len(k)), k]}))
ev = pd.concat(ev_rows) if ev_rows else pd.DataFrame(columns=["route_id", "name", "gps_seq", "gps_d"])
if len(ev):
    print(f"GPS evidence: {len(ev):,} tickets; bus within 300 m of some route stop: {(ev.gps_d<300).mean():.1%}; "
          f"median distance {ev.gps_d.median():.0f} m")
ev = ev[ev.gps_d < 400]
gps_mode = (ev.groupby(["route_id", "name"]).gps_seq
              .agg(gps_n="size", gps_seq=lambda s: s.mode().iloc[0],
                   gps_share=lambda s: (np.abs(s - s.mode().iloc[0]) <= 1).mean())
              .reset_index())

# ---------------------------------------------------------------- decide mapping per (route, name)
pairs = pd.concat([t[["route_id", "start_stop_name"]].rename(columns={"start_stop_name": "name"}),
                   t[["route_id", "end_stop_name"]].rename(columns={"end_stop_name": "name"})])
pairs = pairs.dropna().value_counts().rename("n_tickets").reset_index()
pairs = pairs.merge(gps_mode, on=["route_id", "name"], how="left")

out = []
for p in pairs.itertuples():
    if p.route_id not in route_stop_lists:
        out.append((np.nan, 0.0, np.nan, "no_route")); continue
    seqs, names, _, _ = route_stop_lists[p.route_id]
    nn = norm(p.name)
    sc = np.array([score(nn, x) for x in names])
    best = int(sc.argmax()); s1 = sc[best]
    s2 = np.partition(sc, -2)[-2] if len(sc) > 1 else 0
    has_gps = isinstance(p.gps_n, (int, float, np.integer, np.floating)) and not np.isnan(p.gps_n) \
        and p.gps_n >= 5 and p.gps_share >= 0.5
    if s1 >= 90 and (s1 - s2 >= 3 or not has_gps):
        seq, method = seqs[best], "name"
        if has_gps and abs(p.gps_seq - seq) > 2:
            # strong GPS says otherwise: trust the GPS when the name score is not a near-exact match
            if s1 < 98:
                seq, method = p.gps_seq, "gps_override"
    elif has_gps:
        seq, method = p.gps_seq, "gps"
    elif s1 >= 78 and s1 - s2 >= 3:
        seq, method = seqs[best], "name_fuzzy"
    else:
        seq, method = np.nan, "unmatched"
    out.append((seq, float(s1), float(s1 - s2), method))
pairs[["seq", "name_score", "name_margin", "method"]] = pd.DataFrame(out, index=pairs.index)
pairs = pairs.merge(rs[["route_id", "seq", "stop_name"]].rename(columns={"stop_name": "gtfs_stop_name"}),
                    on=["route_id", "seq"], how="left")
pairs.to_parquet(OUT / "stop_name_map.parquet", index=False)
w = pairs.groupby("method").n_tickets.sum()
print("stop-name mapping (ticket-ends weighted):", (w / w.sum()).round(3).to_dict())

# ---------------------------------------------------------------- apply to tickets
m = pairs.set_index(["route_id", "name"])["seq"]
t["board_seq"] = pd.Series(list(zip(t.route_id, t.start_stop_name))).map(m).to_numpy()
t["alight_seq"] = pd.Series(list(zip(t.route_id, t.end_stop_name))).map(m).to_numpy()

# Tickets whose boarding name is unmatched but whose bus position is known: use GPS directly.
nmax = rs.groupby("route_id").seq.max()
t["status"] = "ok"
t.loc[t.route_id.isna(), "status"] = "no_route"
t.loc[t.status.eq("ok") & (t.board_seq.isna() | t.alight_seq.isna()), "status"] = "stop_unmatched"
t.loc[t.status.eq("ok") & (t.board_seq == t.alight_seq), "status"] = "same_stop"
t.loc[t.status.eq("ok") & (t.board_seq > t.alight_seq), "status"] = "reverse_order"
print("ticket status:", t.status.value_counts(normalize=True).round(3).to_dict())

keep = ["ticket_id", "passenger_count", "amount", "vehicle_number", "route", "route_id", "route_method",
        "start_stop_name", "end_stop_name", "board_seq", "alight_seq", "is_ac", "created_at", "ts", "day",
        "gps_trip_id", "gps_route_id", "lat", "lon", "gap_before_s", "status"]
t[keep].to_parquet(OUT / "tickets_clean.parquet", index=False)
