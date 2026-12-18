#!/usr/bin/env bash
# Copy the stdlib-only parts of pythonutils/IntervalsImportProcess that the box
# needs (snapshots, publication manifests, the daily interval check) into this image's build context.
# The source of truth is pythonutils; don't edit the copies under
# interval-import/pythonutils/ - change them there and re-run this script.
#
# Usage: interval-import/sync-from-pythonutils.sh [path/to/IntervalsImportProcess]
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
SRC="${1:-$HERE/../../pythonutils/IntervalsImportProcess}"
SRC="$(cd "$SRC" && pwd)"
DEST="$HERE/pythonutils"

FILES=(
  sites.tsv
  daily-interval-check.py
  intervals_import/daily_check.py
  intervals_import/run_monthly.py
  intervals_import/month_replicas.py
  intervals_import/request.py
  intervals_import/source_coverage.py
  intervals_import/staged.py
  intervals_import/import_manifest.py
)

for f in "${FILES[@]}"; do
  [[ -f "$SRC/$f" ]] || { echo "missing: $SRC/$f" >&2; exit 1; }
done
rm -rf "$DEST"
mkdir -p "$DEST/intervals_import"
for f in "${FILES[@]}"; do
  cp "$SRC/$f" "$DEST/$f"
done
rev="$(git -C "$SRC" rev-parse HEAD 2>/dev/null || echo unknown)"
chmod +x "$DEST/daily-interval-check.py"
echo "$rev" > "$DEST/SOURCE_REVISION"
echo "copied ${#FILES[@]} files from $SRC ($rev)"
