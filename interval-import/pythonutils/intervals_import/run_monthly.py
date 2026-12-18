"""run-monthly: the shared monthly interval import, for the laptop and the worker.

Design: design-scheduled-import-fly.md ("Snapshots and requests", "Shared
monthly workflow", "Publication", "Reporting and alerts").

    run-monthly snapshot --month 2026-11 [--sites wlce,hmce] [--accept-partial SITE]
                         [--trigger scheduled|rerun] [--replicas SITE=DIR ...]
                         [--lookback-months 12] -o SNAPSHOT
    run-monthly run      --snapshot SNAPSHOT --out OUT [--work WORK]
                         [--image-digest D] [--dry-run]
    run-monthly publish  --out OUT [--intervals SITE=DIR ...]
    run-monthly diagnose --request-id ID
    run-monthly abandon  --snapshot SNAPSHOT
    run-monthly worker   (the Fly Machine: see intervals_import/worker.py)

snapshot  Builds an immutable snapshot from replica folders (on the box, or on
          a laptop from its Syncthing replicas): each requested site's
          <folder>/replicas/ with the month's files and the next month's day-1
          files, manifest.json (path, meter, day, size, sha256 of every file),
          source-coverage.json (every site in sites.tsv, from --lookback-months
          before the month, for the report's older MISSING / PARTIAL months)
          and request.json, whose snapshot_digest is the sha256 of
          manifest.json.

run       Executes one request from a snapshot:
            1. checks the snapshot against its manifest and digest, and each
               requested site's files for both boundary days (the month's
               last day and the next month's first); per-meter SHORT /
               STOPPED findings are warnings;
            2. reads the request's state (read-only). A priced request whose
               OUT/outputs still match its recorded hashes is not prepared
               again: the runner resends its result;
            3. prepares every site in its own work directory: generated INI,
               normaliser, melt (a site's plot names repeat at other sites),
               publishable CSVs in WORK/<site>/outputs. Omitted sites of a
               site-only request are classified (PARTIAL or not) with their
               DB row counts, which the runner checks again under its lock;
            4. runs `runner run` (lock, staged checks, guards, one-transaction
               import and verification, refresh, pricing; see runner.py);
            5. on success, installs into OUT/outputs/<site>/ only files whose
               hashes match the request's recorded result. A failed attempt
               never touches OUT/outputs;
            6. reads the DB's coverage (read-only): the month's half-hours
               against each circuit-mapped register's expected half-hours,
               and older MISSING / PARTIAL months (discover). Findings are
               warnings and never fail the run;
            7. writes receipt.json, report.json and report.txt to OUT
               atomically.
          With --dry-run it stops after preparing and checking the staged
          rows, and writes nothing to the DB (coverage is the DB's current
          state, before any import).

publish   Laptop publication (the box's receiver does this in production):
          checks OUT's receipt is a success and the output files match its
          hashes, then installs them into each site's intervals/ directory
          through temporary names, and records OUT/published.json.

Shared output (stdout, receipt, reports) is allowlisted like the runner's:
counts, codes and meter names, never register IDs, customer IDs or raw
error text. Raw subprocess output goes to OUT/diagnostics/<attempt>.txt;
DB-side detail stays on the request's progress row (`diagnose`).

Exit status: 0 ok (warnings, resent, superseded and abandoned included),
1 failed, 2 bad arguments, 75 busy.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from intervals_import import month_replicas, request as request_mod, source_coverage, staged

IMPORT_DIR = Path(__file__).resolve().parent.parent           # IntervalsImportProcess/
REPO_DIR = IMPORT_DIR.parent
SITES_TSV = IMPORT_DIR / "sites.tsv"
MANIFEST_VERSION = 1
RECEIPT_VERSION = 1
EXIT_OK, EXIT_FAIL, EXIT_USAGE, EXIT_BUSY = 0, 1, 2, 75
SUBPROCESS_TIMEOUT = 30 * 60

Detail = dict[str, Any]


class Failed(Exception):
    """A run stopped: `code` and `shared` are printable, `raw` is not."""

    def __init__(self, stage: str, code: str, raw: str = "", shared: Detail | None = None):
        super().__init__(f"{stage}: {code}")
        self.stage, self.code, self.raw, self.shared = stage, code, raw, shared or {}


# ------------------------------------------------------------------ sites


def site_rows(path: Path = SITES_TSV) -> dict[str, dict[str, str]]:
    """site -> {folder, ini, prefix, esco}, from sites.tsv."""
    out: dict[str, dict[str, str]] = {}
    with open(path, newline="") as fh:
        for line in fh:
            cols = line.rstrip("\n").split("\t")
            if not cols[0] or cols[0].startswith("#") or cols[0] == "site":
                continue
            if len(cols) < 5:
                raise ValueError(f"{path}: expected 5 columns, got {cols!r}")
            out[cols[0]] = {"folder": cols[1], "ini": cols[2], "prefix": cols[3], "esco": cols[4]}
    return out


# --------------------------------------------------------------- helpers


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_json(path: Path, doc: Any) -> None:
    """Atomic: a reader sees the old file or the complete new one."""
    tmp = path.with_name(f".{path.name}.tmp")
    with open(tmp, "w") as fh:
        json.dump(doc, fh, indent=2, sort_keys=True)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def write_text(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def month_days(month: str) -> tuple[date, date, date]:
    """(first day, last day, next month's first day)."""
    first = staged.parse_month(month)
    nxt = month_replicas.next_month_first_day(month)
    return first, nxt - timedelta(days=1), nxt


def completed_month(month: str, now: datetime | None = None) -> str:
    staged.parse_month(month)
    current = (now or datetime.now(UTC)).strftime("%Y-%m")
    if not month < current:
        raise ValueError(f"{month} is not a completed month (UTC month is {current})")
    return month


def _site_dir_arg(text: str) -> tuple[str, str]:
    site, sep, path = text.partition("=")
    if not sep or not site or not path:
        raise argparse.ArgumentTypeError(f"expected SITE=DIR, got {text!r}")
    return site, path


# --------------------------------------------------------------- snapshot


def months_before(month: str, n: int) -> str:
    y, m = int(month[:4]), int(month[5:7])
    k = y * 12 + (m - 1) - n
    return f"{k // 12:04d}-{k % 12 + 1:02d}"


def build_snapshot(month: str, sites: list[str], replicas: dict[str, Path], out: Path,
                   trigger: str = "scheduled", accept_partial: Iterable[str] = (),
                   now: datetime | None = None, lookback: int = 12) -> Detail:
    """Build an immutable snapshot directory and return its request document."""
    rows = site_rows()
    now = (now or datetime.now(UTC)).astimezone(UTC).replace(microsecond=0)
    completed_month(month, now)
    unknown = sorted(set(sites) - set(rows))
    if unknown:
        raise ValueError(f"unknown site(s) {', '.join(unknown)}; see {SITES_TSV}")
    missing = sorted(s for s in rows if s not in replicas)
    if missing:
        raise ValueError(f"replicas needed for every site in sites.tsv (coverage): "
                         f"missing {', '.join(missing)}")
    if lookback < 0:
        raise ValueError("--lookback-months must be 0 or more")
    if out.exists() and any(out.iterdir()):
        raise ValueError(f"snapshot directory {out} is not empty")
    out.mkdir(parents=True, exist_ok=True)

    files: dict[str, list[Detail]] = {}
    for site in sorted(sites):
        folder = rows[site]["folder"]
        dest = out / folder / "replicas"
        dest.mkdir(parents=True)
        src = replicas[site]
        entries = []
        for rel in month_replicas.select_month_files(src, month, next_day=True):
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src / rel, target)
            day = month_replicas.file_date(rel.name)
            entries.append({"path": str(Path(folder) / "replicas" / rel), "meter": rel.parent.name,
                            "day": day.isoformat() if day else None,
                            "size": target.stat().st_size, "sha256": sha256_file(target)})
        if not entries:
            raise ValueError(f"{site}: no replica files for {month} in {src}")
        files[site] = entries

    manifest = {"version": MANIFEST_VERSION, "month": month, "sites": files}
    write_json(out / "manifest.json", manifest)
    source_coverage.write_summary(
        source_coverage.build_summary({s: str(p) for s, p in replicas.items()},
                                      months_before(month, lookback)),
        str(out / "source-coverage.json"))
    req = {
        "id": f"{month}-{trigger}-{now:%Y%m%dT%H%M%SZ}",
        "month": month,
        "sites": sorted(sites),
        "trigger": trigger,
        "created_at": now.isoformat().replace("+00:00", "Z"),
        "snapshot_digest": sha256_file(out / "manifest.json"),
        "accept_partial_sites": sorted(set(accept_partial)),
    }
    request_mod.parse(req, set(rows))          # the same validation the runner applies
    write_json(out / "request.json", req)
    return req


def verify_snapshot(snapshot: Path) -> tuple[request_mod.Request, Detail]:
    """The snapshot's request, after checking every file against the manifest."""
    rows = site_rows()
    try:
        req = request_mod.load(str(snapshot / "request.json"), set(rows))
    except (request_mod.RequestError, OSError) as exc:
        raise Failed("snapshot", "request_invalid", str(exc)) from None
    manifest_path = snapshot / "manifest.json"
    try:
        digest = sha256_file(manifest_path)
        manifest = json.loads(manifest_path.read_text())
    except (OSError, ValueError) as exc:
        raise Failed("snapshot", "snapshot_invalid", str(exc)) from None
    problems: list[str] = []
    if digest != req.snapshot_digest:
        problems.append("manifest.json does not match the request's snapshot_digest")
    if manifest.get("version") != MANIFEST_VERSION or manifest.get("month") != req.month:
        problems.append("manifest version or month does not match the request")
    if sorted(manifest.get("sites", {})) != list(req.sites):
        problems.append("manifest sites do not match the request")
    for site in req.sites:
        folder = rows[site]["folder"]
        listed = {e["path"]: e for e in manifest.get("sites", {}).get(site, [])}
        root = snapshot / folder / "replicas"
        present = {str(p.relative_to(snapshot)) for p in root.rglob("*") if p.is_file()} \
            if root.is_dir() else set()
        for path in sorted(present - set(listed)):
            problems.append(f"{site}: file not in the manifest: {path}")
        for path, entry in sorted(listed.items()):
            p = snapshot / path
            if path not in present:
                problems.append(f"{site}: missing {path}")
            elif p.stat().st_size != entry["size"] or sha256_file(p) != entry["sha256"]:
                problems.append(f"{site}: {path} does not match its manifest hash")
    if problems:
        raise Failed("snapshot", "snapshot_invalid", "\n".join(problems),
                     {"problems": len(problems)})
    return req, manifest


def source_findings(req: request_mod.Request, manifest: Detail, coverage: Detail) -> Detail:
    """Boundary days per requested site (hard), and per-meter gaps (warnings)."""
    _, last, nxt = month_days(req.month)
    sites: Detail = {}
    missing_boundary: dict[str, list[str]] = {}
    for site in req.sites:
        days = {e["day"] for e in manifest["sites"][site]}
        gone = [d.isoformat() for d in (last, nxt) if d.isoformat() not in days]
        if gone:
            missing_boundary[site] = gone
        short, stopped, no_next, active = source_coverage.month_gaps(
            source_coverage.summary_meter_days(coverage, site, since=req.month), req.month)
        sites[site] = {
            "meters": active,
            "short": {m: len(missing) for m, (missing, _) in short.items()},
            "stopped": sorted(stopped),
            "no_next_day": len(no_next),
        }
    if missing_boundary:
        raise Failed("source", "boundary_files_missing", json.dumps(missing_boundary),
                     {"boundary_days_missing": missing_boundary})
    return sites


def _discover() -> Any:
    """discover-missing-months.py, loaded as a module."""
    spec = importlib.util.spec_from_file_location("discover", IMPORT_DIR / "discover-missing-months.py")
    assert spec and spec.loader
    discover = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(discover)
    return discover


def read_only_connection() -> Any:
    from intervals_import import runner
    conn = runner.connect()
    conn.set_session(readonly=True)
    return conn


def classify_omitted(req: request_mod.Request, coverage: Detail) -> tuple[list[str], dict[str, int]]:
    """For a site-only request: the omitted sites that discover calls PARTIAL
    for the month (the DB has fewer days than the source), and every omitted
    site's DB row count for the month. Read without the import lock: the
    runner checks the counts again under it, so an import that finishes in
    between makes the run fail (retry) instead of pricing on a stale list."""
    rows = site_rows()
    omitted = sorted(set(rows) - set(req.sites))
    if not omitted:
        return [], {}
    discover = _discover()
    from intervals_import import runner
    conn = read_only_connection()
    try:
        partial, counts = [], {}
        for site in omitted:
            esco = rows[site]["esco"]
            counts[site] = runner.Runner(conn).esco_rows(esco, req.month)
            with conn.cursor() as cur:
                src, src_days, src_meter_days = discover.source_inputs(
                    site, None, req.month, summary=coverage)
                result = discover.classify(
                    site, [req.month], src, src_days, discover.db_rows_per_month(cur, esco),
                    src_meter_days, discover.db_meter_days_per_month(cur, esco, req.month),
                    req.month, "9999-12")
            conn.rollback()
            if any(r["status"] == "PARTIAL" for r in result):
                partial.append(site)
        return partial, counts
    finally:
        conn.close()


def omitted_sites(req: request_mod.Request, coverage: Detail) -> tuple[list[str], dict[str, int]]:
    try:
        return classify_omitted(req, coverage)
    except Exception as exc:
        raise Failed("guards", "omitted_classify_failed", f"{type(exc).__name__}: {exc}",
                     {"error_type": type(exc).__name__}) from None


def request_state(req: request_mod.Request) -> tuple[str | None, dict[str, dict[str, str]] | None]:
    from intervals_import import runner
    conn = read_only_connection()
    try:
        return runner.request_state(conn, req.id)
    finally:
        conn.close()


# --------------------------------------------------------------- prepare


class Log:
    """Raw subprocess output for one attempt: OUT/diagnostics/<attempt>.txt."""

    def __init__(self, out: Path):
        self.path = out / "diagnostics" / f"{datetime.now(UTC):%Y%m%dT%H%M%S%fZ}.txt"
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, text: str) -> None:
        with open(self.path, "a") as fh:
            fh.write(text)


def normaliser_python() -> str:
    """The interpreter that runs smip_normaliser: NORMALISER_PYTHON, else this
    one if it can import the package (the image), else the repo's venv."""
    if os.environ.get("NORMALISER_PYTHON"):
        return os.environ["NORMALISER_PYTHON"]
    if importlib.util.find_spec("smip_normaliser") is not None:
        return sys.executable
    return str(REPO_DIR / "smip-normaliser" / ".venv" / "bin" / "python")


def normaliser_env(npy: str) -> dict[str, str]:
    """normaliser_multi_month runs the `normaliser` console script from PATH:
    put the normaliser interpreter's bin directory first (the venv, or the
    image's /usr/local/bin, which has a `normaliser` shim)."""
    env = dict(os.environ)
    env["PATH"] = os.pathsep.join([str(Path(npy).parent), env.get("PATH", "")])
    return env


def run_step(log: Log, stage: str, site: str, cmd: list[str], cwd: Path,
             env: dict[str, str] | None = None) -> None:
    log.write(f"\n$ {' '.join(cmd)}   (cwd {cwd})\n")
    try:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                              timeout=SUBPROCESS_TIMEOUT, env=env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.write(f"{type(exc).__name__}: {exc}\n")
        raise Failed(stage, f"{stage}_failed", str(exc), {"site": site}) from None
    log.write(proc.stdout + proc.stderr + f"[exit {proc.returncode}]\n")
    if proc.returncode != 0:
        raise Failed(stage, f"{stage}_failed", proc.stderr[-4000:], {"site": site})


def prepare_site(site: str, req: request_mod.Request, snapshot: Path, work: Path,
                 log: Log) -> Detail:
    """Normalise and melt one site in fresh directories under WORK/<site>
    (OUT is not touched: see install_outputs). Returns its paths."""
    row = site_rows()[site]
    first, last, _ = month_days(req.month)
    token = staged.month_token(req.month)
    base = work / site
    if base.exists():
        shutil.rmtree(base)
    testbed, melted, outputs = base / "testbed", base / "melted", base / "outputs"
    shutil.copytree(snapshot / row["folder"] / "replicas", testbed / "replicas")
    for d in (testbed / "intervals", melted, outputs):
        d.mkdir(parents=True)
    npy = normaliser_python()
    env = normaliser_env(npy)
    run_step(log, "normalise", site, [npy, "-m", "smip_normaliser.site_ini", "--prefix",
                                      row["prefix"], "--month", req.month, "-o",
                                      str(testbed / row["ini"])], testbed, env)
    run_step(log, "normalise", site, [npy, "-m", "smip_normaliser.normaliser_multi_month",
                                      "--config-file", row["ini"], "--start-date",
                                      first.isoformat(), "--end-date", last.isoformat()],
             testbed, env)
    produced = sorted((testbed / "intervals").glob(f"{row['prefix']}-*{token}.csv"))
    if not any(p.name.startswith(f"{row['prefix']}-intervals-") for p in produced):
        raise Failed("normalise", "normalise_no_output", f"no interval files in {testbed}",
                     {"site": site})
    for p in produced:
        shutil.copy2(p, outputs / p.name)
    for p in sorted(outputs.glob(f"{row['prefix']}-intervals-*{token}.csv")):
        run_step(log, "melt", site, [sys.executable, "-m", "intervals_import.melt-interval-hh",
                                     str(p), str(melted)], IMPORT_DIR)
    if not staged.staged_files(str(melted), req.month):
        raise Failed("melt", "melt_no_output", f"no melted files in {melted}", {"site": site})
    return {"melted": melted, "outputs": outputs}


def outputs_match(out: Path, hashes: dict[str, dict[str, str]]) -> bool:
    """OUT/outputs/<site> holds exactly the recorded files, hashes matching."""
    for site, files in hashes.items():
        target = out / "outputs" / site
        if not target.is_dir():
            return False
        if sorted(p.name for p in target.iterdir()) != sorted(files):
            return False
        if any(sha256_file(target / n) != sha for n, sha in files.items()):
            return False
    return bool(hashes)


def install_outputs(out: Path, hashes: dict[str, dict[str, str]],
                    sources: dict[str, Path]) -> list[str]:
    """Make OUT/outputs/<site> hold exactly the recorded files. Each comes
    from OUT/outputs/<site> (already there) or the site's freshly prepared
    outputs, and only if its hash matches the recorded one (design:
    "restore only files whose hashes match the committed result"). A site
    with a file that can't be matched is left as it was; returns those
    files. A site is swapped in whole, through a temporary directory."""
    problems: list[str] = []
    root = out / "outputs"
    root.mkdir(parents=True, exist_ok=True)
    for site, files in sorted(hashes.items()):
        target = root / site
        found: dict[str, Path] = {}
        for name, sha in sorted(files.items()):
            if Path(name).name != name or name.startswith("."):
                problems.append(f"{site}/{name}")
                continue
            for d in (target, sources.get(site)):
                if d is not None and (d / name).is_file() and sha256_file(d / name) == sha:
                    found[name] = d / name
                    break
            else:
                problems.append(f"{site}/{name}")
        if len(found) != len(files):
            continue
        if outputs_match(out, {site: files}):
            continue
        staging, old = root / f".{site}.new", root / f".{site}.old"
        for d in (staging, old):
            if d.exists():
                shutil.rmtree(d)
        staging.mkdir()
        for name, src in found.items():
            shutil.copy2(src, staging / name)
        if target.exists():
            os.replace(target, old)
        os.replace(staging, target)
        shutil.rmtree(old, ignore_errors=True)
    return problems


# --------------------------------------------------------------- coverage


COVERAGE_SQL = """
WITH m AS (SELECT %(start)s::timestamptz AS s, %(end)s::timestamptz AS e,
                  %(prev)s::timestamptz AS p),
slots AS (SELECT generate_series(m.s, m.e - interval '30 minutes', interval '30 minutes') AS t
          FROM m),
regs AS (
    SELECT DISTINCT r.register_id, mt.name AS meter, r.nature
    FROM flows.circuit_register cr
    JOIN flows.meter_registers r ON r.register_id = cr.register
    JOIN flows.meter_registry mt ON mt.id = r.meter_id
    JOIN flows.escos e ON e.id = mt.esco
    CROSS JOIN m
    WHERE e.code = %(esco)s AND cr.start_time < m.e AND (cr.end_time IS NULL OR cr.end_time > m.s)
),
expected AS (
    SELECT g.register_id, count(*) AS expected
    FROM regs g JOIN slots s ON EXISTS (
        SELECT 1 FROM flows.circuit_register cr
        WHERE cr.register = g.register_id AND cr.start_time <= s.t
          AND (cr.end_time IS NULL OR s.t < cr.end_time))
    GROUP BY g.register_id
),
present AS (
    SELECT h.register_id,
           count(*) FILTER (WHERE h."timestamp" >= m.s AND EXISTS (
               SELECT 1 FROM flows.circuit_register cr
               WHERE cr.register = h.register_id AND cr.start_time <= h."timestamp"
                 AND (cr.end_time IS NULL OR h."timestamp" < cr.end_time))) AS present,
           count(*) FILTER (WHERE h."timestamp" < m.s) AS previous,
           max(h."timestamp") AS last
    FROM flows.register_interval_hh h CROSS JOIN m
    WHERE h.register_id IN (SELECT register_id FROM regs)
      AND h."timestamp" >= m.p AND h."timestamp" < m.e
    GROUP BY h.register_id
)
SELECT g.meter, g.nature, x.expected, coalesce(p.present, 0), coalesce(p.previous, 0),
       p.last
FROM regs g JOIN expected x ON x.register_id = g.register_id
LEFT JOIN present p ON p.register_id = g.register_id
ORDER BY g.meter, g.nature
"""

DAYS_SQL = """
SELECT count(DISTINCT (h."timestamp" AT TIME ZONE 'UTC')::date)
FROM flows.register_interval_hh h
JOIN flows.meter_registers r ON r.register_id = h.register_id
JOIN flows.meter_registry mt ON mt.id = r.meter_id
JOIN flows.escos e ON e.id = mt.esco
WHERE e.code = %(esco)s AND h."timestamp" >= %(start)s AND h."timestamp" < %(end)s
"""


def month_coverage(cur: Any, esco: str, month: str) -> Detail:
    """The DB's coverage of one site's month against what it should hold:
    every register mapped to a circuit (flows.circuit_register) during the
    month should have a row for each half-hour of its mapping. A register
    with rows this month or last is active: short if it has fewer than
    expected. One with none since before last month is counted as silent
    (long-stopped or retired, still mapped), not listed as short."""
    first, last, nxt = month_days(month)
    prev = staged.parse_month(months_before(month, 1))
    start = datetime(first.year, first.month, 1, tzinfo=UTC)
    end = datetime(nxt.year, nxt.month, 1, tzinfo=UTC)
    params = {"esco": esco, "start": start, "end": end,
              "prev": datetime(prev.year, prev.month, 1, tzinfo=UTC)}
    cur.execute(COVERAGE_SQL, params)
    regs = cur.fetchall()
    cur.execute(DAYS_SQL, params)
    days_row = cur.fetchone()
    short: list[Detail] = []
    silent: list[str] = []
    expected = present = 0
    for meter, nature, exp, pres, previous, last_ts in regs:
        if not pres and not previous:
            silent.append(f"{meter} {nature}")
            continue
        expected += exp
        present += pres
        if pres < exp:
            short.append({"meter": meter, "nature": nature, "missing": exp - pres,
                          "last": last_ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%MZ")
                          if last_ts else None})
    return {"days_in_month": (last - first).days + 1,
            "days_with_rows": int(days_row[0]) if days_row else 0,
            "registers": len(regs) - len(silent), "half_hours_expected": expected,
            "half_hours_present": present, "short": short, "silent": silent}


def db_coverage(req: request_mod.Request, coverage: Detail) -> Detail:
    """Read-only: every site's month coverage, and older MISSING / PARTIAL
    months (discover, from the coverage summary's since to the month
    before the target)."""
    rows = site_rows()
    discover = _discover()
    conn = read_only_connection()
    try:
        out: Detail = {"since": coverage.get("since"), "sites": {}, "older": []}
        with conn.cursor() as cur:
            for site in sorted(rows):
                esco = rows[site]["esco"]
                out["sites"][site] = month_coverage(cur, esco, req.month)
                since = coverage["since"]
                if since >= req.month:
                    continue
                src, src_days, src_meter_days = discover.source_inputs(
                    site, None, since, summary=coverage)
                db = discover.db_rows_per_month(cur, esco)
                classified = discover.classify(
                    site, set(src) | {ym for ym in db if ym >= since}, src, src_days, db,
                    src_meter_days, discover.db_meter_days_per_month(cur, esco, since),
                    since, req.month)
                out["older"] += [{k: r[k] for k in ("site", "month", "status", "src_days",
                                                    "db_days", "meters")}
                                 for r in classified if r["status"] in ("MISSING", "PARTIAL")]
        return out
    finally:
        conn.rollback()
        conn.close()


def coverage_warnings(doc: Detail) -> None:
    cov = doc.get("coverage") or {}
    short = sum(len(s["short"]) for s in cov.get("sites", {}).values())
    older = cov.get("older", [])
    extra = [{"code": c, "count": n} for c, n in (
        ("registers_short", short),
        ("older_months_missing", sum(1 for r in older if r["status"] == "MISSING")),
        ("older_months_partial", sum(1 for r in older if r["status"] == "PARTIAL"))) if n]
    if extra:
        doc["warnings"] = list(doc.get("warnings") or []) + extra
        if doc.get("status") == "ok":
            doc["status"] = "warn"


def add_coverage(doc: Detail, req: request_mod.Request, coverage: Detail, log: Log) -> None:
    """The report's DB coverage; a failure to read it is a warning only."""
    try:
        doc["coverage"] = db_coverage(req, coverage)
    except Exception as exc:  # never fails the run: it has already finished
        log.write(f"\ncoverage: {type(exc).__name__}: {exc}\n")
        doc["warnings"] = list(doc.get("warnings") or []) + [
            {"code": "coverage_unavailable", "count": 1}]
        if doc.get("status") == "ok":
            doc["status"] = "warn"
        return
    coverage_warnings(doc)


# --------------------------------------------------------------- report


def source_warnings(doc: Detail) -> None:
    """Short and stopped meters are warnings (design: "Reporting and alerts"):
    add their counts and turn an ok run into warn."""
    source = doc.get("source", {})
    short = sum(len(s.get("short", {})) for s in source.values())
    stopped = sum(len(s.get("stopped", [])) for s in source.values())
    extra = [{"code": c, "count": n} for c, n in (("meters_short", short),
                                                   ("meters_stopped", stopped)) if n]
    if extra:
        doc["warnings"] = list(doc.get("warnings") or []) + extra
        if doc.get("status") == "ok":
            doc["status"] = "warn"


def render_text(doc: Detail) -> str:
    """The human report. Copes with a document from any stage, including a
    snapshot that failed before its request was read (no month or id)."""
    lines = [f"Interval import {doc.get('month', '?')} ({doc.get('trigger', '?')}): "
             f"{str(doc.get('status', 'failed')).upper()}",
             f"request {doc.get('request_id', '?')}"]
    if doc.get("code"):
        lines.append(f"code {doc['code']} at stage {doc.get('stage', '?')}")
    for site in sorted(set(doc.get("sites", {})) | set(doc.get("source", {}))):
        s = doc.get("sites", {}).get(site, {})
        src = doc.get("source", {}).get(site, {})
        lines.append(f"- {site}: {s.get('rows', '-')} rows, {s.get('registers', '-')} registers, "
                     f"verified {s.get('verified', '-')}; meters {src.get('meters', '-')}, "
                     f"short {len(src.get('short', {}))}, stopped {len(src.get('stopped', []))}")
        for meter, n in sorted(src.get("short", {}).items()):
            lines.append(f"    SHORT {meter}: {n} day(s) missing")
        for meter in src.get("stopped", []):
            lines.append(f"    STOPPED {meter}")
        if src.get("no_next_day"):
            lines.append(f"    {src['no_next_day']} meter(s) without the next month's day-1 file")
    cov = doc.get("coverage") or {}
    for site, c in sorted(cov.get("sites", {}).items()):
        pct = (100.0 * c["half_hours_present"] / c["half_hours_expected"]
               if c["half_hours_expected"] else 100.0)
        lines.append(f"- {site} DB: {c['half_hours_present']}/{c['half_hours_expected']} "
                     f"expected half-hours ({pct:.2f}%) on {c['registers']} mapped registers, "
                     f"days {c['days_with_rows']}/{c['days_in_month']}, short {len(c['short'])}, "
                     f"silent {len(c['silent'])}")
        for r in c["short"]:
            lines.append(f"    DB SHORT {r['meter']} {r['nature']}: {r['missing']} half-hour(s) "
                         f"missing, last {r['last'] or 'none'}")
    for r in cov.get("older", []):
        meters = f" ({', '.join(r['meters'])})" if r.get("meters") else ""
        lines.append(f"older {r['site']} {r['month']} {r['status']}: source days {r['src_days']}, "
                     f"DB days {r['db_days']}{meters}")
    billing = doc.get("billing")
    if billing:
        lines.append("billing: " + ", ".join(f"{k} {v}" for k, v in sorted(billing.items())))
    for w in doc.get("warnings", []):
        lines.append(f"warning {w.get('code')}: {w.get('count', '')}".rstrip(": "))
    return "\n".join(lines) + "\n"


def finish(out: Path, doc: Detail) -> Detail:
    """Write receipt.json, report.json and report.txt (allowlisted)."""
    receipt_keys = ("version", "request_id", "month", "trigger", "status", "code", "stage",
                    "snapshot_digest", "image_digest", "output_hashes", "sites", "warnings",
                    "billing", "resent", "counts", "finished_at")
    receipt = {k: doc[k] for k in receipt_keys if k in doc}
    write_json(out / "report.json", doc)
    write_text(out / "report.txt", render_text(doc))
    write_json(out / "receipt.json", receipt)
    return receipt


# --------------------------------------------------------------- commands


def cmd_snapshot(args: argparse.Namespace) -> int:
    rows = site_rows()
    syncthing = Path(os.environ.get("SYNCTHING", Path.home() / "syncthing"))
    replicas = {s: syncthing / r["folder"] / "replicas" for s, r in rows.items()}
    replicas.update({s: Path(p) for s, p in args.replicas})
    sites = args.sites.split(",") if args.sites else sorted(rows)
    try:
        req = build_snapshot(args.month, sites, replicas, Path(args.output).resolve(),
                             args.trigger, args.accept_partial, lookback=args.lookback_months)
    except (ValueError, request_mod.RequestError, OSError) as exc:
        print(json.dumps({"event": "interval_import_snapshot", "status": "failed",
                          "error": str(exc)}))
        return EXIT_FAIL
    print(json.dumps({"event": "interval_import_snapshot", "status": "ok", "request_id": req["id"],
                      "month": req["month"], "sites": req["sites"],
                      "snapshot_digest": req["snapshot_digest"], "snapshot": str(args.output)}))
    return EXIT_OK


def image_digest(arg: str | None) -> str | None:
    if arg:
        return arg
    if os.environ.get("IMAGE_DIGEST"):
        return os.environ["IMAGE_DIGEST"]
    ref = os.environ.get("FLY_IMAGE_REF", "")
    return ref.split("@", 1)[1] if "@" in ref else None


def cmd_run(args: argparse.Namespace) -> int:
    # absolute: the steps run in other working directories (the testbed, IMPORT_DIR)
    snapshot, out = Path(args.snapshot).resolve(), Path(args.out).resolve()
    work = Path(args.work).resolve() if args.work else out / "work"
    doc: Detail = {"version": RECEIPT_VERSION, "event": "interval_import", "status": "failed"}
    try:
        out.mkdir(parents=True, exist_ok=True)
        log = Log(out)
    except OSError as exc:
        print(json.dumps({**doc, "code": "out_unwritable", "stage": "source",
                          "counts": {"error_type": type(exc).__name__}}, sort_keys=True))
        return EXIT_FAIL
    digest = image_digest(args.image_digest)
    code = EXIT_FAIL
    try:
        req, manifest = verify_snapshot(snapshot)
        doc.update(request_id=req.id, month=req.month, trigger=req.trigger,
                   snapshot_digest=req.snapshot_digest, image_digest=digest)
        try:
            completed_month(req.month)
        except ValueError as exc:
            raise Failed("source", "month_not_completed", str(exc)) from None
        if not digest and not args.dry_run:
            raise Failed("source", "image_digest_missing",
                         "no --image-digest, IMAGE_DIGEST or FLY_IMAGE_REF")
        try:
            coverage = source_coverage.load_summary(str(snapshot / "source-coverage.json"))
            for site in site_rows():                 # every site, from at most the month
                source_coverage.summary_site(coverage, site, req.month)
        except (OSError, ValueError) as exc:
            raise Failed("source", "coverage_invalid", str(exc)) from None
        doc["source"] = source_findings(req, manifest, coverage)
        if args.dry_run:
            partial, _ = omitted_sites(req, coverage)
            prepared = {site: prepare_site(site, req, snapshot, work, log) for site in req.sites}
            sites = {}
            for site, p in prepared.items():
                checked = staged.check_site(staged.staged_files(str(p["melted"]), req.month),
                                            req.month)
                sites[site] = {"files": len(checked.files), "rows": checked.rows,
                               "registers": len(checked.registers),
                               "errors": len(checked.errors), "warnings": len(checked.warnings)}
                if checked.errors:
                    log.write(f"\n{site} staged errors:\n" + "\n".join(checked.errors) + "\n")
            failed = any(s["errors"] for s in sites.values())
            doc.update(status="failed" if failed else "dry_run", sites=sites,
                       partial_sites=partial,
                       code="staged_checks_failed" if failed else None)
            source_warnings(doc)
            if not failed:
                add_coverage(doc, req, coverage, log)
            doc = {k: v for k, v in doc.items() if v is not None}
            code = EXIT_FAIL if failed else EXIT_OK
        else:
            code = execute(req, snapshot, out, work, digest or "", coverage, doc, log)
    except Failed as exc:
        log.write(f"\n[{exc.stage}] {exc.code}\n{exc.raw}\n")
        doc.update(status="failed", code=exc.code, stage=exc.stage)
        if exc.shared:
            doc["counts"] = exc.shared
        code = EXIT_FAIL
    except Exception as exc:  # anything else: a code and the class name only
        log.write(f"\n{type(exc).__name__}: {exc}\n")
        doc.update(status="failed", code="internal_error",
                   counts={"error_type": type(exc).__name__})
        code = EXIT_FAIL
    doc["finished_at"] = datetime.now(UTC).isoformat()
    receipt = finish(out, doc)
    print(json.dumps({"event": "interval_import", **receipt}, sort_keys=True))
    return code


def execute(req: request_mod.Request, snapshot: Path, out: Path, work: Path, digest: str,
            coverage: Detail, doc: Detail, log: Log) -> int:
    """A real run: prepare unless the request's outputs can be recovered,
    run the runner, then install the outputs and add the DB coverage."""
    try:
        status, recorded = request_state(req)
    except Exception as exc:  # e.g. unreachable: the runner reports it properly
        log.write(f"\nrequest state: {type(exc).__name__}: {exc}\n")
        status, recorded = None, None
    if status in ("superseded", "abandoned") or (
            status == "done" and recorded and outputs_match(out, recorded)):
        prepared: dict[str, Detail] = {}          # the runner returns without reading them
    else:
        prepared = {site: prepare_site(site, req, snapshot, work, log) for site in req.sites}
    partial, omitted_rows = omitted_sites(req, coverage)
    cmd = [sys.executable, "-m", "intervals_import.runner", "run",
           "--request", str(snapshot / "request.json"), "--image-digest", digest]
    for site in req.sites:
        p = prepared.get(site, {"melted": work / site / "melted",
                                "outputs": out / "outputs" / site})
        cmd += ["--site", f"{site}={p['melted']}", "--outputs", f"{site}={p['outputs']}"]
    for site in partial:
        cmd += ["--partial-site", site]
    for site, n in sorted(omitted_rows.items()):
        cmd += ["--omitted-rows", f"{site}={n}"]
    log.write(f"\n$ {' '.join(cmd)}\n")
    proc = subprocess.run(cmd, cwd=IMPORT_DIR, capture_output=True, text=True)
    log.write(proc.stdout + proc.stderr + f"[exit {proc.returncode}]\n")
    try:
        result = json.loads(proc.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise Failed("import", "runner_output_invalid", proc.stderr[-4000:]) from None
    for key in ("status", "code", "stage", "sites", "billing", "warnings",
                "output_hashes", "resent", "counts"):
        if key in result:
            doc[key] = result[key]
    if doc.get("status") not in ("ok", "warn"):
        return proc.returncode
    hashes = result.get("output_hashes") or {}
    problems = install_outputs(out, hashes, {s: Path(p["outputs"]) for s, p in prepared.items()})
    if problems or not hashes:
        log.write("\noutputs not recoverable: " + ", ".join(problems) + "\n")
        raise Failed("outputs", "outputs_unrecoverable", "\n".join(problems),
                     {"files": len(problems)})
    source_warnings(doc)
    add_coverage(doc, req, coverage, log)
    return proc.returncode


def cmd_publish(args: argparse.Namespace) -> int:
    out = Path(args.out).resolve()
    rows = site_rows()
    syncthing = Path(os.environ.get("SYNCTHING", Path.home() / "syncthing"))
    targets = {s: syncthing / r["folder"] / "intervals" for s, r in rows.items()}
    targets.update({s: Path(p) for s, p in args.intervals})
    try:
        receipt = json.loads((out / "receipt.json").read_text())
    except (OSError, ValueError) as exc:
        print(json.dumps({"event": "interval_publish", "status": "failed",
                          "code": "receipt_invalid", "error": str(exc)}))
        return EXIT_FAIL
    base = {"event": "interval_publish", "request_id": receipt.get("request_id"),
            "month": receipt.get("month"), "trigger": receipt.get("trigger")}
    if receipt.get("status") not in ("ok", "warn"):
        print(json.dumps({**base, "status": "failed", "code": "receipt_not_success",
                          "receipt_status": receipt.get("status")}))
        return EXIT_FAIL
    hashes: dict[str, dict[str, str]] = receipt.get("output_hashes") or {}
    problems = []
    for site, files in hashes.items():
        for name, sha in files.items():
            p = out / "outputs" / site / name
            if not p.is_file() or sha256_file(p) != sha:
                problems.append(f"{site}/{name}")
        if not targets.get(site) or not targets[site].is_dir():
            problems.append(f"{site}: no intervals directory {targets.get(site)}")
    if not hashes or problems:
        print(json.dumps({**base, "status": "failed", "code": "outputs_mismatch",
                          "problems": problems}))
        return EXIT_FAIL
    for site, files in sorted(hashes.items()):
        for name in sorted(files):
            tmp = targets[site] / f".{name}.publishing"
            shutil.copy2(out / "outputs" / site / name, tmp)
            os.replace(tmp, targets[site] / name)
    record = {**base, "output_hashes": hashes, "published_at": datetime.now(UTC).isoformat(),
              "targets": {s: str(targets[s]) for s in hashes}}
    write_json(out / "published.json", record)
    print(json.dumps({**base, "status": "ok", "files": sum(len(f) for f in hashes.values()),
                      "published_at": record["published_at"]}))
    return EXIT_OK


def passthrough(args: argparse.Namespace) -> int:
    """diagnose / abandon: the runner's commands."""
    cmd = [sys.executable, "-m", "intervals_import.runner", args.command]
    if args.command == "diagnose":
        cmd += ["--request-id", args.request_id]
    else:
        cmd += ["--request", str(Path(args.snapshot).resolve() / "request.json")]
    return subprocess.run(cmd, cwd=IMPORT_DIR).returncode


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="run-monthly", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    snap = sub.add_parser("snapshot", help="build a snapshot and its request.json")
    snap.add_argument("--month", required=True)
    snap.add_argument("--sites", help="comma-separated; default every site in sites.tsv")
    snap.add_argument("--accept-partial", action="append", default=[], metavar="SITE")
    snap.add_argument("--trigger", choices=("scheduled", "rerun"), default="rerun")
    snap.add_argument("--replicas", type=_site_dir_arg, action="append", default=[],
                      metavar="SITE=DIR", help="default $SYNCTHING/<folder>/replicas")
    snap.add_argument("--lookback-months", type=int, default=12,
                      help="source coverage from this many months before --month, for the "
                           "report's older MISSING / PARTIAL months (default 12)")
    snap.add_argument("-o", "--output", required=True)

    run = sub.add_parser("run", help="execute a snapshot's request")
    run.add_argument("--snapshot", required=True)
    run.add_argument("--out", required=True, help="receipt, reports, outputs, diagnostics")
    run.add_argument("--work", help="per-site work directories (default OUT/work)")
    run.add_argument("--image-digest", help="default $IMAGE_DIGEST, or from $FLY_IMAGE_REF")
    run.add_argument("--dry-run", action="store_true",
                     help="prepare and check only; no DB writes")

    pub = sub.add_parser("publish", help="install a successful run's outputs (laptop)")
    pub.add_argument("--out", required=True)
    pub.add_argument("--intervals", type=_site_dir_arg, action="append", default=[],
                     metavar="SITE=DIR", help="default $SYNCTHING/<folder>/intervals")

    diag = sub.add_parser("diagnose", help="raw detail for a request (operators)")
    diag.add_argument("--request-id", required=True)
    abandon = sub.add_parser("abandon", help="retire a pending request")
    abandon.add_argument("--snapshot", required=True)
    sub.add_parser("worker", help="the Fly Machine's attempt: fetch from the box, run, upload "
                                  "(intervals_import/worker.py)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "snapshot":
        return cmd_snapshot(args)
    if args.command == "run":
        return cmd_run(args)
    if args.command == "publish":
        return cmd_publish(args)
    if args.command == "worker":
        from intervals_import import worker
        return worker.main()
    return passthrough(args)


if __name__ == "__main__":
    sys.exit(main())
