#!/usr/bin/env bash
# Build a self-contained web-app bundle (code + the ~130 MB of tables the app reads) in deploy/space/.
# Works as a Hugging Face Space (Docker SDK) or any Docker host.
set -euo pipefail
cd "$(dirname "$0")/.."
OUT=deploy/space
rm -rf "$OUT"; mkdir -p "$OUT/data/processed"
cp -R app web "$OUT/"
rm -rf "$OUT/app/__pycache__"
for f in stops route_stops routes route_segments traveltime headway crowding route_hour; do
  cp "data/processed/$f.parquet" "$OUT/data/processed/"
done
cp data/processed/model_meta.json "$OUT/data/processed/"
cp deploy/Dockerfile deploy/requirements-app.txt "$OUT/"
cp deploy/SPACE_README.md "$OUT/README.md"
du -sh "$OUT"
