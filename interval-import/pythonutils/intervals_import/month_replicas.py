"""Select and copy one month's replica files into a normaliser testbed.

The normaliser reads every file under testbed/replicas and only then keeps
readings inside the month's UTC window. Each replica file holds one UTC day,
named by that day, so copying just the month's files gives the same output
for a fraction of the work.

Layout (as written by syncthing / profile_download):

    <replicas>/<meter folder>/EML<serial>-<element>-<YYYYMMDD>.csv
    <replicas>/<meter folder>/EML<serial>-<YYYYMMDD>x.csv     (older duplicates)

A file is selected when it sits directly inside a meter folder and its name
ends with `-<YYYYMMDD>[letters/_].csv` for a real date in the month. Files at
the top level (config.*.properties, File-stats-*.csv), deeper folders, hidden
files and syncthing temp files are never selected.

Usage:
    python -m intervals_import.month_replicas SRC_REPLICAS DEST_REPLICAS --month YYYY-MM

Also copies the next month's day-1 files: the month's last interval
(<last day> 23:30) is read(next day 00:00) - read(23:30), so the normaliser
needs that first read of the following day (issue #3).

Prints the number of files copied; exits 1 if the month has no files.
"""

from __future__ import annotations

import argparse
import re
import shutil
import sys
from datetime import date
from pathlib import Path

# -YYYYMMDD, then an optional letter/underscore suffix (e.g. the older `x`
# duplicates), then .csv at the very end of the name.
DATE_IN_NAME_RE = re.compile(r"-(\d{4})(\d{2})(\d{2})[A-Za-z_]*\.csv$")
MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")


def parse_month(month: str) -> tuple[int, int]:
    """Parse 'YYYY-MM' into (year, month); raise ValueError if invalid."""
    m = MONTH_RE.match(month)
    if not m:
        raise ValueError(f"invalid month {month!r} (expected YYYY-MM)")
    year, mon = int(m.group(1)), int(m.group(2))
    if not 1 <= mon <= 12:
        raise ValueError(f"invalid month {month!r} (month must be 01-12)")
    return year, mon


def file_date(filename: str) -> date | None:
    """Return the day a replica file covers, from its name, or None."""
    if filename.startswith("."):
        return None
    m = DATE_IN_NAME_RE.search(filename)
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:  # e.g. 20270229, 20261332
        return None


def next_month_first_day(month: str) -> date:
    year, mon = parse_month(month)
    return date(year + 1, 1, 1) if mon == 12 else date(year, mon + 1, 1)


def select_month_files(replicas_dir: Path, month: str, next_day: bool = False) -> list[Path]:
    """Return the month's files as paths relative to replicas_dir, sorted.

    With next_day, also the files dated the 1st of the following month (needed
    for the month's last 23:30 interval). Only files directly inside a meter
    folder (depth 2) are considered.
    """
    year, mon = parse_month(month)
    first_of_next = next_month_first_day(month)
    selected: list[Path] = []
    for meter_dir in sorted(p for p in replicas_dir.iterdir() if p.is_dir()):
        if meter_dir.name.startswith("."):
            continue
        for f in sorted(meter_dir.iterdir()):
            if not f.is_file():
                continue
            d = file_date(f.name)
            if d is None:
                continue
            if (d.year == year and d.month == mon) or (next_day and d == first_of_next):
                selected.append(f.relative_to(replicas_dir))
    return selected


def copy_month_files(replicas_dir: Path, dest_dir: Path, month: str) -> int:
    """Copy the month's files, plus the next month's day-1 files, into dest_dir,
    keeping meter folders. Returns the number of files copied."""
    files = select_month_files(replicas_dir, month, next_day=True)
    for rel in files:
        target = dest_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(replicas_dir / rel, target)
    return len(files)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("src", type=Path, help="site replicas dir")
    ap.add_argument("dest", type=Path, help="testbed replicas dir")
    ap.add_argument("--month", required=True, help="YYYY-MM")
    args = ap.parse_args(argv)

    try:
        parse_month(args.month)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if not args.src.is_dir():
        print(f"error: replicas dir not found: {args.src}", file=sys.stderr)
        return 2

    if not select_month_files(args.src, args.month):
        print(f"FAIL: no replica files for {args.month} in {args.src}", file=sys.stderr)
        return 1
    n = copy_month_files(args.src, args.dest, args.month)
    in_month = select_month_files(args.dest, args.month)
    meters = len({rel.parts[0] for rel in in_month})
    print(f"   copied {n} replica file(s) for {args.month} from {meters} meter folder(s)"
          f" ({n - len(in_month)} of them dated {next_month_first_day(args.month)},"
          f" for the last 23:30 interval)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
