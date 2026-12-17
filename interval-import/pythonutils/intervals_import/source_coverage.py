"""Per-meter coverage of the SMIP replica files (no DB access, stdlib only).

Replica layout: <replicas>/<Plot>.<C|G|F>/EML<serial>-<element>-<YYYYMMDD>.csv,
one file per meter element per UTC day, reads at 00:00 .. 23:30.

Only consumer (.C) and generation (.G) folders are counted - those are the ones
the normaliser turns into intervals. Files without a data row (empty, or the
CSV header only - the meter didn't answer that day) don't count as a day.

The coverage summary (build_summary / load_summary) holds what
check-source-coverage.py and discover-missing-months.py read from the replicas,
so they can run from a snapshot that only has the target month's files
(design-scheduled-import-fly.md, "The snapshot"). It is versioned; readers
refuse a version they don't know. Write one with:

    python -m intervals_import.source_coverage --since YYYY-MM -o FILE \
        hmce=/path/to/HMCE/replicas wlce=/path/to/WLCE/replicas
"""

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import date, timedelta

SUMMARY_VERSION = 1
MONTH_RE = re.compile(r"\d{4}-(0[1-9]|1[0-2])")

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


def month_file_counts(replicas_dir):
    """Every dated file under the replicas, all folders, data row or not.

    Returns ({YYYY-MM: file count}, {YYYY-MM: set of day-of-month ints}); this
    is what discover-missing-months reports as SOURCE_FILES and SRC_DAYS.
    """
    counts = Counter()
    days = defaultdict(set)
    if not os.path.isdir(replicas_dir):
        return counts, days
    for _dirpath, _dirs, files in os.walk(replicas_dir):
        for fn in files:
            m = DATE_FILE_RE.search(fn)
            if m:
                ymd = m.group(1)  # YYYYMMDD from filename
                ym = f"{ymd[:4]}-{ymd[4:6]}"
                counts[ym] += 1
                days[ym].add(int(ymd[6:]))
    return counts, days


def meters_since(since):
    """Per-meter days are kept from the month before `since` (for STOPPED)."""
    first, _, _ = month_bounds(since)
    return (first - timedelta(days=1)).replace(day=1)


def check_month(ym, what="month"):
    if not isinstance(ym, str) or not MONTH_RE.fullmatch(ym):
        raise ValueError(f"invalid {what} {ym!r} (expected YYYY-MM)")
    return ym


def build_summary(replicas_by_site, since):
    """The versioned coverage summary for {site: replicas dir}, from `since` on.

    {"version": 1, "since": "YYYY-MM",
     "sites": {site: {
        "months": {YYYY-MM: {"files": n, "days": [day-of-month, ...]}},  # >= since
        "meters": {meter: {YYYY-MM: [day-of-month, ...]}}}}}  # >= month before since

    months: every dated file (month_file_counts); meters: days with a data
    file in .C/.G folders (meter_days).
    """
    check_month(since, "since")
    meter_start = meters_since(since)
    sites = {}
    for site, replicas in sorted(replicas_by_site.items()):
        if not os.path.isdir(replicas):
            raise ValueError(f"replicas dir missing for {site}: {replicas}")
        counts, days = month_file_counts(replicas)
        months = {ym: {"files": counts[ym], "days": sorted(days[ym])}
                  for ym in sorted(counts) if ym >= since}
        meters = {}
        for meter, ds in sorted(meter_days(replicas, since=meter_start).items()):
            by_month = defaultdict(list)
            for d in sorted(ds):
                by_month[f"{d:%Y-%m}"].append(d.day)
            meters[meter] = dict(sorted(by_month.items()))
        sites[site] = {"months": months, "meters": meters}
    return {"version": SUMMARY_VERSION, "since": since, "sites": sites}


def load_summary(path):
    """Read a coverage summary; refuse a version this code doesn't know."""
    with open(path) as fh:
        summary = json.load(fh)
    version = summary.get("version") if isinstance(summary, dict) else None
    if version != SUMMARY_VERSION:
        raise ValueError(f"{path}: coverage summary version {version!r} is not supported "
                         f"(expected {SUMMARY_VERSION})")
    check_month(summary.get("since"), "since")
    return summary


def summary_site(summary, site, since=None):
    """One site's part of the summary. Refuses a `since` (YYYY-MM) earlier than
    the summary's own, which would silently miss months."""
    if since is not None and since < summary["since"]:
        raise ValueError(f"the coverage summary starts at {summary['since']}, "
                         f"after the requested {since}")
    try:
        return summary["sites"][site]
    except KeyError:
        raise ValueError(f"site {site!r} is not in the coverage summary") from None


def summary_month_files(summary, site, since=None):
    """Same as month_file_counts(), for months >= the summary's since."""
    months = summary_site(summary, site, since)["months"]
    return (Counter({ym: v["files"] for ym, v in months.items()}),
            defaultdict(set, {ym: set(v["days"]) for ym, v in months.items()}))


def summary_meter_days(summary, site, since=None):
    """Same as meter_days(), from the month before the summary's since."""
    out = defaultdict(set)
    for meter, by_month in summary_site(summary, site, since)["meters"].items():
        for ym, dom in by_month.items():
            y, m = int(ym[:4]), int(ym[5:7])
            out[meter].update(date(y, m, d) for d in dom)
    return out


def write_summary(summary, path):
    tmp = f"{path}.tmp"
    with open(tmp, "w") as fh:
        json.dump(summary, fh, sort_keys=True, separators=(",", ":"))
        fh.write("\n")
    os.replace(tmp, path)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Write the versioned source-coverage summary.")
    ap.add_argument("replicas", nargs="+", metavar="SITE=REPLICAS_DIR")
    ap.add_argument("--since", required=True, help="first month to summarise, YYYY-MM")
    ap.add_argument("-o", "--output", required=True)
    args = ap.parse_args(argv)
    replicas_by_site = {}
    for item in args.replicas:
        site, sep, path = item.partition("=")
        if not sep or not site or not path:
            ap.error(f"expected SITE=REPLICAS_DIR, got {item!r}")
        replicas_by_site[site] = path
    try:
        write_summary(build_summary(replicas_by_site, args.since), args.output)
    except ValueError as e:
        print(f"source_coverage: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
