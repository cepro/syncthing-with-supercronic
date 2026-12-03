"""Daily check of the replica files: late files and quiet meters (no DB, stdlib only).

Two findings the monthly import on the 3rd can't see:

  late files   (meter, day) pairs dated in an already-imported month that weren't
               there on the previous run -> that month needs a re-run
  quiet meters meters with files in the last `active_days` whose newest file is
               `quiet_days`+ days old -> reported once when they go quiet and once
               when they come back

"New since the last run" is a diff against a small JSON state file, not file
mtimes: profile_download rewrites files it already has, so mtimes change without
new data. The state keeps, per site, the meter days seen for each imported month
in the lookback window, the meters whose next-month day-1 closing reads have
arrived for each month, and the meters currently reported as quiet. A late
closing read requests a re-run of the preceding month, even if its own month
has not been imported yet.

A month counts as imported from `import_day` of the following month (the monthly
run is on the 3rd). The first time a month enters the window it is only recorded
(a baseline), so the first run after deploying reports no late files.
"""

from datetime import date, timedelta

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


def check_site(site, replicas, state, today, *, lookback_months=6, import_day=3,
               quiet_days=3, active_days=35, site_quiet_share=0.5):
    """Check one site's replicas against its previous state.

    state: this site's previous state dict ({} on the first run).
    Returns (findings, new_state); findings are dicts ready to print as JSON.
    """
    months = imported_months(today, lookback_months, import_day)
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
                findings.append({**base, "kind": "late_files", "month": ym,
                                 "meter": meter, "days": "01", "n_days": 1,
                                 "closing_read": f"{nxt}"})
            findings.append({**base, "kind": "rerun_needed", "month": ym,
                             "meters": sorted(set(late) | late_closing),
                             "action": f"re-run {site} {ym}"})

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
                     "late_months": late_months, "baselined": baselined})
    return findings, {"months": new_months, "closing_reads": new_closing, "quiet": new_quiet}
