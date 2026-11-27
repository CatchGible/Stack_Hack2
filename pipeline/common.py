"""Shared paths and helpers for the crowding pipeline."""
from pathlib import Path
import math

ROOT = Path(__file__).resolve().parents[1]
GTFS_DIR = ROOT / "ps2" / "delhi_buses_static_gtfs_v1"
TICKETS_ZIP = ROOT / "ps2" / "October-Delhi.csv.zip"
GPS_7Z = ROOT / "ps1" / "delhi-dtc-bus-gtfs-rt-2026-10.7z"

OUT = ROOT / "data" / "processed"
GPS_OUT = ROOT / "data" / "gps_daily"     # small per-day aggregates from the GPS feed
TMP = ROOT / "data" / "tmp"               # one extracted SQLite day at a time (deleted after use)
for p in (OUT, GPS_OUT, TMP):
    p.mkdir(parents=True, exist_ok=True)

TZ = "Asia/Kolkata"

# Stop-visit detection: a GPS ping within this many metres of a stop counts as "at the stop".
STOP_RADIUS_M = 60
# Grid cell used to pre-filter ping/stop pairs (degrees). ~0.0015 deg ≈ 165 m at Delhi's latitude.
CELL_DEG = 0.0015


def haversine_m(lat1, lon1, lat2, lon2):
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def con():
    import duckdb
    c = duckdb.connect()
    c.execute(f"SET TimeZone='{TZ}'")
    c.execute("SET preserve_insertion_order=false")
    return c
