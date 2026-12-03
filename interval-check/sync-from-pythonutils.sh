#!/usr/bin/env bash
# Copy the daily interval check from the pythonutils repo into this image's
# build context. The source of truth is pythonutils/IntervalsImportProcess;
# don't edit the copies here - change them there and re-run this script.
#
# Usage: interval-check/sync-from-pythonutils.sh [path/to/IntervalsImportProcess]
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
SRC="${1:-$HERE/../../pythonutils/IntervalsImportProcess}"
SRC="$(cd "$SRC" && pwd)"

FILES=(
  daily-interval-check.py
  sites.tsv
  intervals_import/daily_check.py
  intervals_import/source_coverage.py
)

for f in "${FILES[@]}"; do
  [[ -f "$SRC/$f" ]] || { echo "missing: $SRC/$f" >&2; exit 1; }
done
mkdir -p "$HERE/intervals_import"
for f in "${FILES[@]}"; do
  cp "$SRC/$f" "$HERE/$f"
done
chmod +x "$HERE/daily-interval-check.py"
echo "copied ${#FILES[@]} files from $SRC ($(git -C "$SRC" rev-parse --short HEAD 2>/dev/null || echo '?'))"
