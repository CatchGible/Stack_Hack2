#!/usr/bin/env bash
# Rebuild every output from the raw data. Safe to re-run: the GPS step skips days already done.
#   ./run_pipeline.sh            full run (~45 min on a laptop, most of it the GPS step)
#   ./run_pipeline.sh --no-gps   reuse data/gps_daily/ (skip the 31-day GPS extraction)
# Needs: Python 3.10+, `pip install -r requirements.txt`, and 7-Zip's `7zz` on PATH
# (macOS: brew install sevenzip · Ubuntu: apt install 7zip).
set -euo pipefail
cd "$(dirname "$0")/pipeline"
PY="${PYTHON:-python3}"

step() { echo; echo "=== $* ==="; }
step "0  tickets: zip -> parquet";            $PY s00_tickets_raw.py
step "1  static GTFS -> route tables";        $PY s01_gtfs.py
if [[ "${1:-}" != "--no-gps" ]]; then
  step "2  GPS: 31 days, one at a time";      $PY s02_gps_days.py
fi
step "3  tickets: routes + stop matching";    $PY s03_tickets.py
step "4  GPS: hourly supply / travel times";  $PY s04_gps_tables.py
step "4.5 calibration from dwell times";      $PY s045_calibrate.py
step "5  crowding model";                     $PY s05_crowding.py
step "6  validation + figures";               $PY s06_validate.py
rm -f ../data/processed/planner_cache.pkl
echo; echo "Done. Start the app with:  uvicorn app.main:app --port 8000"
