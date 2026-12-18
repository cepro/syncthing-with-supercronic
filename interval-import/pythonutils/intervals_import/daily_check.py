"""Daily check of the replica files: late files and quiet meters (no DB, stdlib only).

Two findings the monthly import on the 4th can't see:

  late files   files for an already-imported month that weren't there when it
               was imported -> that month needs a re-run
  quiet meters meters with files in the last `active_days` whose newest file is
               `quiet_days`+ days old -> reported once when they go quiet and once
               when they come back

Baseline: the last successful import of each site-month, as its compact
manifest (intervals_import/import_manifest.py), when there is one. The replica
files of the month (and the next month's day 1) are compared with it file by
file, by name and sha256 - not by mtime, because profile_download rewrites files
it already has:

  late_files    a (meter, day) with a data file now and no file at import time
  closing_read  a meter's next-month day-1 file (it closes the month's 23:30
                interval) that had no data at import time
  new_stream    a new file (e.g. another register element) for a meter-day that
                was already imported
  changed_file  an imported file whose sha256 has changed

Each difference is recorded in the state file when it is first detected and
when it was notified, and is notified (printed) once. A newer manifest for the
month (a re-run) replaces the baseline and clears its differences.

Months imported before manifests existed (no manifest in the lookback window)
use the older state-file baseline: the meter days and closing-read meters seen
on earlier runs. The first time such a month enters the window it is only
recorded, so the first run after deploying reports no late files. A month
counts as imported from `import_day` of the following month (the monthly run is
on the 4th).
"""

from datetime import date, timedelta

from intervals_import.import_manifest import (
    load_manifest, manifest_digest, manifest_path, scan_files)
from intervals_import.source_coverage import day_ranges, meter_days, month_bounds

EVENT = "interval_check"


def add_months(d, n):
    """First day of the month n months after d's month (n may be negative)."""
    m = d.year * 12 + (d.month - 1) + n
    return date(m // 12, m % 12 + 1, 1)


def imported_months(today, lookback_months, import_day):
    """Months ('YYYY-MM', oldest first) that the monthly run has already imported
    and that are still inside the lookback window."""
    newest = add_months(today, -1 if today.day >= import_day else -2)
    oldest = add_months(today, -lookback_months)
    out, m = [], oldest
    while m <= newest:
        out.append(f"{m:%Y-%m}")
        m = add_months(m, 1)
    return out


def window_months(today, lookback_months):
    """Completed months ('YYYY-MM') inside the lookback window, oldest first."""
    out, m = [], add_months(today, -lookback_months)
    while m < today.replace(day=1):
        out.append(f"{m:%Y-%m}")
        m = add_months(m, 1)
    return out


def load_site_manifests(manifests_dir, site, months):
    """{month: compact manifest} for the months that have one.

    Raises ValueError for a manifest that can't be used (unknown version, or
    written for another site or month)."""
    out = {}
    for ym in months:
        manifest = load_manifest(manifest_path(manifests_dir, site, ym), site, ym)
        if manifest is not None:
            out[ym] = manifest
    return out


def _manifest_differences(replicas, ym, manifest):
    """[(key, item)] for each current data file that differs from the manifest."""
    first, _last, nxt = month_bounds(ym)
    files = {(f["meter"], f["file"]): f["sha256"] for f in manifest["files"]}
    meter_days_then = {(f["meter"], f["day"]) for f in manifest["files"]}
    closing = set(manifest["closing_reads"])
    out = []
    for f in scan_files(replicas, first, nxt):
        if not f["data"]:
            continue
        meter, name, day = f["meter"], f["file"], f["day"]
        imported_day = meter in closing if day == nxt else (meter, f"{day}") in meter_days_then
        if not imported_day:
            if day == nxt:
                key, kind = f"closing_read:{meter}", "closing_read"
            else:
                key, kind = f"late_files:{meter}:{day}", "late_files"
        elif (meter, name) not in files:
            key, kind = f"new_stream:{meter}/{name}", "new_stream"
        elif files[(meter, name)] != f["sha256"]:
            key, kind = f"changed_file:{meter}/{name}:{f['sha256']}", "changed_file"
        else:
            continue
        item = {"kind": kind, "meter": meter, "day": f"{day}"}
        if kind in ("new_stream", "changed_file"):
            item["file"] = name
        out.append((key, item))
    return out


def check_manifest_month(site, replicas, ym, manifest, prev, today):
    """Compare one month's replicas with its import manifest.

    prev: this month's previous entry in state["manifest_diffs"] (or None).
    Returns (findings, entry): findings for differences not notified before,
    and the new state entry {"manifest", "request_id", "items"}.
    """
    digest = manifest_digest(manifest)
    items = dict(prev["items"]) if prev and prev.get("manifest") == digest else {}
    for key, item in _manifest_differences(replicas, ym, manifest):
        if key not in items:
            items[key] = {**item, "detected": f"{today}", "notified": None}

    base = {"event": EVENT, "site": site, "month": ym, "baseline": "manifest"}
    findings, late_days, meters = [], {}, set()
    for key, item in sorted(items.items()):
        if item.get("notified"):
            continue
        item["notified"] = f"{today}"
        meters.add(item["meter"])
        if item["kind"] == "late_files":
            late_days.setdefault(item["meter"], []).append(date.fromisoformat(item["day"]))
        elif item["kind"] == "closing_read":
            findings.append({**base, "kind": "closing_read", "meter": item["meter"],
                             "closing_read": item["day"]})
        else:
            findings.append({**base, "kind": item["kind"], "meter": item["meter"],
                             "day": item["day"], "file": item["file"]})
    for meter, ds in sorted(late_days.items()):
        findings.insert(0, {**base, "kind": "late_files", "meter": meter,
                            "days": day_ranges(ds), "n_days": len(ds)})
    if meters:
        findings.append({**base, "kind": "rerun_needed", "meters": sorted(meters),
                         "action": f"re-run {site} {ym}"})
    entry = {"manifest": digest, "request_id": manifest.get("request_id"), "items": items}
    return findings, entry


def check_site(site, replicas, state, today, *, manifests=None, lookback_months=6,
               import_day=4, quiet_days=3, active_days=35, site_quiet_share=0.5):
    """Check one site's replicas against its import manifests and previous state.

    state: this site's previous state dict ({} on the first run).
    manifests: {YYYY-MM: compact manifest} of this site's imported months (see
        load_site_manifests); months without one use the older state baseline.
    Returns (findings, new_state); findings are dicts ready to print as JSON.
    """
    window = window_months(today, lookback_months)
    manifests = {ym: m for ym, m in (manifests or {}).items() if ym in window}
    months = [ym for ym in imported_months(today, lookback_months, import_day)
              if ym not in manifests]
    since = today - timedelta(days=active_days)
    if months:
        since = min(since, month_bounds(months[0])[0])
    days = meter_days(replicas, since=since)

    findings = []
    base = {"event": EVENT, "site": site}

    # --- late files -------------------------------------------------------------
    prev_months = state.get("months", {})
    prev_closing = state.get("closing_reads", {})
    new_months, new_closing, late_months, baselined = {}, {}, [], []
    for ym in months:
        first, last, nxt = month_bounds(ym)
        current = {}
        for meter, ds in days.items():
            dom = {d.day for d in ds if first <= d <= last}
            if dom:
                current[meter] = dom
        if ym not in prev_months:
            baselined.append(ym)
            new_months[ym] = {m: sorted(v) for m, v in sorted(current.items())}
            new_closing[ym] = sorted(m for m in current if nxt in days.get(m, ()))
            continue
        prev = {m: set(v) for m, v in prev_months[ym].items()}
        late = {}
        for meter, dom in sorted(current.items()):
            added = dom - prev.get(meter, set())
            if added:
                late[meter] = added
        # union: days never disappear from the state, so a replicas dir that is
        # briefly empty or unmounted can't make old files look new later
        merged = {m: set(v) for m, v in prev.items()}
        for meter, dom in current.items():
            merged.setdefault(meter, set()).update(dom)
        new_months[ym] = {m: sorted(v) for m, v in sorted(merged.items())}
        # Next month's midnight closes this month's 23:30 interval. Track its
        # arrival separately, including when the next month is not imported yet.
        # Older state files baseline this new dependency on their first run.
        closing = {m for m in merged if nxt in days.get(m, ())}
        previous_closing = set(prev_closing.get(ym, ()))
        late_closing = closing - previous_closing if ym in prev_closing else set()
        new_closing[ym] = sorted(previous_closing | closing)
        if late or late_closing:
            late_months.append(ym)
            for meter, added in late.items():
                findings.append({**base, "kind": "late_files", "month": ym,
                                 "meter": meter, "days": day_ranges(
                                     [date(first.year, first.month, d) for d in added]),
                                 "n_days": len(added)})
            for meter in sorted(late_closing):
                findings.append({**base, "kind": "closing_read", "month": ym,
                                 "meter": meter, "closing_read": f"{nxt}"})
            findings.append({**base, "kind": "rerun_needed", "month": ym,
                             "meters": sorted(set(late) | late_closing),
                             "action": f"re-run {site} {ym}"})

    # --- late files against the import manifests ---------------------------------
    prev_diffs = state.get("manifest_diffs", {})
    new_diffs = {}
    for ym in sorted(manifests):
        month_findings, new_diffs[ym] = check_manifest_month(
            site, replicas, ym, manifests[ym], prev_diffs.get(ym), today)
        findings.extend(month_findings)
        if month_findings:
            late_months.append(ym)

    # --- quiet meters -----------------------------------------------------------
    active_since = today - timedelta(days=active_days)
    newest = {m: max(ds) for m, ds in days.items() if ds and max(ds) >= active_since}
    quiet_now = {m: d for m, d in newest.items() if (today - d).days >= quiet_days}
    prev_quiet = dict(state.get("quiet", {}))
    new_quiet = dict(prev_quiet)

    site_quiet = (len(quiet_now) >= 3 and newest
                  and len(quiet_now) / len(newest) > site_quiet_share)
    if site_quiet:
        # most meters at once: a download or sync problem, not the meters.
        # One finding, and leave the per-meter state alone.
        findings.append({**base, "kind": "site_quiet", "quiet": len(quiet_now),
                         "meters": len(newest),
                         "last_file": f"{max(newest.values())}"})
    else:
        for meter, last in sorted(quiet_now.items()):
            if meter not in prev_quiet:
                new_quiet[meter] = f"{last}"
                findings.append({**base, "kind": "quiet_meter", "meter": meter,
                                 "last_file": f"{last}",
                                 "days_quiet": (today - last).days})
        for meter, was in sorted(prev_quiet.items()):
            if meter in newest and meter not in quiet_now:
                del new_quiet[meter]
                findings.append({**base, "kind": "meter_back", "meter": meter,
                                 "quiet_since": was, "last_file": f"{newest[meter]}"})

    findings.append({**base, "kind": "summary", "date": f"{today}",
                     "meters_active": len(newest), "quiet": len(new_quiet),
                     "late_months": sorted(late_months), "baselined": baselined,
                     "manifest_months": sorted(manifests),
                     "open_differences": sum(len(e["items"]) for e in new_diffs.values())})
    return findings, {"months": new_months, "closing_reads": new_closing, "quiet": new_quiet,
                      "manifest_diffs": new_diffs}
