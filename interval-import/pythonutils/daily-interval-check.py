#!/usr/bin/env python3
"""Daily check of the replica files for late files and quiet meters.

Usage:
    daily-interval-check.py [--sites wlce,hmce] [--state PATH] [--manifests DIR]
                            [--dry-run] ...

Runs on the syncthing box (supercronic, daily) or anywhere with the replicas.
Read-only on the replicas, no DB access, stdlib only. For each site in sites.tsv
it prints one JSON line per finding plus a summary line to stdout, which on the
box goes through fly-log-shipper to Grafana Loki:

  late_files    meter days in an already-imported month with no file at import
  closing_read  a next-month day-1 file that closes an imported month's 23:30
                interval and wasn't there at import
  new_stream    a new file for a meter-day that was already imported
  changed_file  an imported file whose sha256 has changed
  rerun_needed  one per site and month with any of the above:
                "re-run <site> <month>"
  quiet_meter   a meter has had no file for --quiet-days days (reported once)
  meter_back    a quiet meter has files again
  site_quiet    most of a site's meters are quiet at once (download/sync problem)
  summary       one per site per run
  error         the site could not be checked (its state is left as it was)

The baseline for a month is the compact manifest of its last successful import
(<manifests>/<site>/<YYYY-MM>.json, written on the box from the import's
receipt); new_stream and changed_file need one. Months imported before
manifests existed fall back to the state file's record of earlier runs.
Each difference is notified once and kept in the state file (detected and
notified dates) until a newer manifest replaces the baseline.

Logic and state format: intervals_import/daily_check.py; manifest format:
intervals_import/import_manifest.py. Exit status 1 if any site errored, else 0.

SYNCTHING env var overrides ~/syncthing. INTERVAL_CHECK_STATE overrides the
default state path ($SYNCTHING/.interval-check/state.json), and
INTERVAL_CHECK_MANIFESTS the manifests dir ($SYNCTHING/interval-import/manifests).
"""

import argparse
import json
import os
import sys
from datetime import date, datetime, timezone

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

from intervals_import.daily_check import (  # noqa: E402
    EVENT, check_site, load_site_manifests, window_months)

SITES_FILE = os.path.join(BASE, "sites.tsv")
SYNCTHING = os.environ.get("SYNCTHING", os.path.expanduser("~/syncthing"))


def read_sites():
    """{site: syncthing folder} from sites.tsv."""
    sites = {}
    with open(SITES_FILE) as fh:
        for line in fh:
            if line.startswith("#") or not line.strip():
                continue
            cols = line.rstrip("\n").split("\t")
            if cols[0] != "site":
                sites[cols[0]] = cols[1]
    return sites


def load_state(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except FileNotFoundError:
        return {}


def save_state(path, state):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w") as fh:
        json.dump(state, fh, indent=1, sort_keys=True)
    os.replace(tmp, path)


def emit(obj):
    print(json.dumps(obj), flush=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--sites", help="comma-separated sites (default: all in sites.tsv)")
    ap.add_argument("--state", default=os.environ.get(
        "INTERVAL_CHECK_STATE", os.path.join(SYNCTHING, ".interval-check", "state.json")))
    ap.add_argument("--today", type=date.fromisoformat,
                    default=datetime.now(timezone.utc).date(),
                    help="YYYY-MM-DD, UTC today by default")
    ap.add_argument("--lookback-months", type=int, default=6,
                    help="imported months to watch for late files (default 6)")
    ap.add_argument("--manifests", default=os.environ.get(
        "INTERVAL_CHECK_MANIFESTS", os.path.join(SYNCTHING, "interval-import", "manifests")),
                    help="dir of import manifests, <site>/<YYYY-MM>.json")
    ap.add_argument("--import-day", type=int, default=4,
                    help="day of month the monthly import runs (default 4); for months "
                         "without a manifest")
    ap.add_argument("--quiet-days", type=int, default=3,
                    help="a meter is quiet when its newest file is this many days old "
                         "(default 3; a day's file normally lands early the next day)")
    ap.add_argument("--active-days", type=int, default=35,
                    help="only meters with a file in this many days are watched (default 35)")
    ap.add_argument("--dry-run", action="store_true", help="don't write the state file")
    args = ap.parse_args()

    all_sites = read_sites()
    sites = args.sites.split(",") if args.sites else list(all_sites)
    state = load_state(args.state)
    errors = 0

    for site in sites:
        if site not in all_sites:
            emit({"event": EVENT, "kind": "error", "site": site,
                  "error": "unknown site (see sites.tsv)"})
            errors += 1
            continue
        replicas = os.path.join(SYNCTHING, all_sites[site], "replicas")
        if not os.path.isdir(replicas):
            emit({"event": EVENT, "kind": "error", "site": site,
                  "error": f"replicas dir missing: {replicas}"})
            errors += 1
            continue
        try:
            manifests = load_site_manifests(
                args.manifests, site, window_months(args.today, args.lookback_months))
        except (OSError, ValueError) as e:
            emit({"event": EVENT, "kind": "error", "site": site, "error": f"manifest: {e}"})
            errors += 1
            continue
        findings, state[site] = check_site(
            site, replicas, state.get(site, {}), args.today, manifests=manifests,
            lookback_months=args.lookback_months, import_day=args.import_day,
            quiet_days=args.quiet_days, active_days=args.active_days)
        for f in findings:
            emit(f)

    if not args.dry_run:
        save_state(args.state, state)
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()
