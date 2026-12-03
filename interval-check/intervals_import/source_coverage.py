"""Per-meter coverage of the SMIP replica files (no DB access, stdlib only).

Replica layout: <replicas>/<Plot>.<C|G|F>/EML<serial>-<element>-<YYYYMMDD>.csv,
one file per meter element per UTC day, reads at 00:00 .. 23:30.

Only consumer (.C) and generation (.G) folders are counted - those are the ones
the normaliser turns into intervals. Files without a data row (empty, or the
CSV header only - the meter didn't answer that day) don't count as a day.
"""

import os
import re
from collections import defaultdict
from datetime import date, timedelta

DATE_FILE_RE = re.compile(r"(\d{8})[.]csv$")
METER_DIR_RE = re.compile(r"[.][CG]$")


def has_data_row(path):
    """True if the CSV has a non-blank line after its header."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(512)
    except OSError:
        return False
    _header, _, rest = head.partition(b"\n")
    return bool(rest.strip())


def meter_days(replicas_dir, since=None):
    """Return {meter folder: set of dates that have a file with data}.

    since: optional date; files dated before it are skipped (not opened).
    """
    days = defaultdict(set)
    if not os.path.isdir(replicas_dir):
        return days
    for entry in os.scandir(replicas_dir):
        if not entry.is_dir() or not METER_DIR_RE.search(entry.name):
            continue
        for dirpath, _dirs, files in os.walk(entry.path):
            for fn in files:
                m = DATE_FILE_RE.search(fn)
                if not m:
                    continue
                ymd = m.group(1)
                try:
                    d = date(int(ymd[:4]), int(ymd[4:6]), int(ymd[6:]))
                except ValueError:
                    continue
                if since and d < since:
                    continue
                if has_data_row(os.path.join(dirpath, fn)):
                    days[entry.name].add(d)
    return days


def month_bounds(ym):
    """'2026-10' -> (date(2026,10,1), date(2026,10,31), date(2026,11,1))."""
    first = date(int(ym[:4]), int(ym[5:7]), 1)
    nxt = (first + timedelta(days=32)).replace(day=1)
    return first, nxt - timedelta(days=1), nxt


def day_ranges(days):
    """[d1, d2, d3, d5] -> '01-03, 05' (day-of-month ranges)."""
    days = sorted(days)
    out, start, prev = [], None, None
    for d in days:
        if prev is not None and d == prev + timedelta(days=1):
            prev = d
            continue
        if start is not None:
            out.append(_fmt(start, prev))
        start = prev = d
    if start is not None:
        out.append(_fmt(start, prev))
    return ", ".join(out)


def _fmt(a, b):
    return f"{a:%d}" if a == b else f"{a:%d}-{b:%d}"


def month_gaps(days_by_meter, ym):
    """Per-meter gaps for month ym.

    Returns (short, stopped, no_next_day, active):
      short        {meter: (sorted missing dates, last date with a file this month)}
                   - has files this month, but not every day
      stopped      {meter: last file date}       - files last month, none this month
      no_next_day  [meter]  - complete month but no file for the next month's 1st,
                              so the last day's 23:30 interval can't be computed yet
      active       number of meters with files this month
    Meters with no files this month or last month are treated as retired and ignored.
    """
    first, last, nxt = month_bounds(ym)
    prev_first, _, _ = month_bounds(f"{first - timedelta(days=1):%Y-%m}")
    all_days = {first + timedelta(days=i) for i in range((last - first).days + 1)}

    short, stopped, no_next_day, active = {}, {}, [], 0
    for meter, days in sorted(days_by_meter.items()):
        in_month = {d for d in days if first <= d <= last}
        if in_month:
            active += 1
            missing = all_days - in_month
            if missing:
                short[meter] = (sorted(missing), max(in_month))
            elif nxt not in days:
                no_next_day.append(meter)
        elif any(prev_first <= d < first for d in days):
            stopped[meter] = max(d for d in days if d < first)
    return short, stopped, no_next_day, active
