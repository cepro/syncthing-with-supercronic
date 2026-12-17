"""Compact manifest of the replica files a successful import used (stdlib only).

The daily check's baseline for a site-month is the last successful import of
it, not the newest snapshot (which may belong to a failed or pending request).
On the box, `interval-import-receive` writes one compact manifest per site and
month from a `success` receipt, from the request's snapshot:

    <manifests>/<site>/<YYYY-MM>.json
    {"version": 1, "site": "hmce", "month": "2026-10",
     "request_id": "...", "snapshot_digest": "...",
     "files": [{"meter": "Plot-01.C", "file": "EML1-A-20261001.csv",
                "day": "2026-10-01", "sha256": "..."}, ...],
     "closing_reads": ["Plot-01.C", ...]}

`files` lists every file in the snapshot's .C/.G meter folders dated in the
month or on the next month's day 1. `closing_reads` lists the meters whose
next-month day-1 file had a data row (it closes the month's 23:30 interval).
A new manifest replaces the previous one for that site-month.

Usage (box):
    python -m intervals_import.import_manifest --site hmce --month 2026-10 \\
        --request-id ID --snapshot-digest SHA SNAPSHOT_REPLICAS -o MANIFEST

Design: design-scheduled-import-fly.md, "Daily check for late files and quiet
meters".
"""

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import date

from intervals_import.source_coverage import DATE_FILE_RE, METER_DIR_RE, month_bounds

MANIFEST_VERSION = 1
MONTH_RE = re.compile(r"\d{4}-(0[1-9]|1[0-2])")


def file_info(path):
    """(sha256 hex, has a data row) for one replica file."""
    with open(path, "rb") as fh:
        content = fh.read()
    _header, _, rest = content.partition(b"\n")
    return hashlib.sha256(content).hexdigest(), bool(rest.strip())


def scan_files(replicas_dir, first, last):
    """Replica files in .C/.G meter folders dated first..last (inclusive).

    Returns [{"meter", "file", "day" (date), "sha256", "data" (bool)}] sorted by
    meter and file; `file` is the path relative to the meter folder.
    """
    out = []
    if not os.path.isdir(replicas_dir):
        return out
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
                if not first <= d <= last:
                    continue
                path = os.path.join(dirpath, fn)
                try:
                    sha, data = file_info(path)
                except OSError:
                    continue
                out.append({"meter": entry.name,
                            "file": os.path.relpath(path, entry.path).replace(os.sep, "/"),
                            "day": d, "sha256": sha, "data": data})
    return sorted(out, key=lambda f: (f["meter"], f["file"]))


def build_manifest(site, month, replicas_dir, request_id=None, snapshot_digest=None):
    """The compact manifest of a snapshot's replicas for one site-month."""
    if not MONTH_RE.fullmatch(month or ""):
        raise ValueError(f"invalid month {month!r} (expected YYYY-MM)")
    if not site:
        raise ValueError("site is required")
    if not os.path.isdir(replicas_dir):
        raise ValueError(f"replicas dir missing: {replicas_dir}")
    first, _last, nxt = month_bounds(month)
    files = scan_files(replicas_dir, first, nxt)
    return {
        "version": MANIFEST_VERSION, "site": site, "month": month,
        "request_id": request_id, "snapshot_digest": snapshot_digest,
        "files": [{"meter": f["meter"], "file": f["file"], "day": f"{f['day']}",
                   "sha256": f["sha256"]} for f in files],
        "closing_reads": sorted({f["meter"] for f in files if f["day"] == nxt and f["data"]}),
    }


def manifest_path(manifests_dir, site, month):
    return os.path.join(manifests_dir, site, f"{month}.json")


def write_manifest(manifest, path):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w") as fh:
        json.dump(manifest, fh, sort_keys=True, separators=(",", ":"))
        fh.write("\n")
    os.replace(tmp, path)


def manifest_digest(manifest):
    """Identifies a manifest's contents (files and closing reads)."""
    body = json.dumps([manifest["files"], manifest["closing_reads"]],
                      sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()


def load_manifest(path, site=None, month=None):
    """Read a compact manifest; None if there is none. Raises ValueError for an
    unknown version or one that belongs to another site or month."""
    try:
        with open(path) as fh:
            manifest = json.load(fh)
    except FileNotFoundError:
        return None
    if not isinstance(manifest, dict) or manifest.get("version") != MANIFEST_VERSION:
        raise ValueError(f"{path}: manifest version is not {MANIFEST_VERSION}")
    if (site and manifest.get("site") != site) or (month and manifest.get("month") != month):
        raise ValueError(f"{path}: manifest is for {manifest.get('site')} "
                         f"{manifest.get('month')}, not {site} {month}")
    return manifest


def main(argv=None):
    ap = argparse.ArgumentParser(description="Write a site-month's compact import manifest.")
    ap.add_argument("replicas", help="the snapshot's replicas dir for the site")
    ap.add_argument("--site", required=True)
    ap.add_argument("--month", required=True, help="YYYY-MM")
    ap.add_argument("--request-id")
    ap.add_argument("--snapshot-digest")
    ap.add_argument("-o", "--output", required=True)
    args = ap.parse_args(argv)
    try:
        manifest = build_manifest(args.site, args.month, args.replicas,
                                  args.request_id, args.snapshot_digest)
    except ValueError as e:
        print(f"import_manifest: {e}", file=sys.stderr)
        return 2
    write_manifest(manifest, args.output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
