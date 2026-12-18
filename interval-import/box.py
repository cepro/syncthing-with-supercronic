#!/usr/bin/env python3
"""The box's side of the scheduled interval import (stdlib only).

Design: pythonutils/IntervalsImportProcess/design-scheduled-import-fly.md
("Snapshots and requests", "Publication", "Reporting and alerts").

    box.py init                     directories and permissions (sshd start)
    box.py start [--month YYYY-MM] [--sites a,b] [--accept-partial SITE]
                 [--scheduled]      build a snapshot, take the pending slot,
                                    start the worker Machine
    box.py start --retry            start the worker again for the pending request
    box.py receive                  act on the worker's receipts (cron, every 5 min)
    box.py abandon ID               free the slot of an abandoned request
    box.py status                   the pending request and recent attempts
    box.py deadline [--month M]     09:00 UTC on the 4th (cron): was the month's
                                    scheduled import published? logs ok / missed

Layout under /var/syncthing/interval-import (never inside a Syncthing share):

    box.lock                 flock shared with the profile downloads
    requests/pending         the pending request ID (read key: read-only)
    requests/<id>/           immutable snapshot: replicas, manifest.json,
                             source-coverage.json, request.json
    inbound/<id>/<attempt>/  the worker's uploads (write key: write-only)
    attempts/<id>/<attempt>/ the receiver moves each attempt here first, so the
                             worker can no longer change what it checks
    publication/<id>/        published.json, event-emitted
    abandoned/<id>.json
    manifests/<site>/<month>.json   daily-check baseline (import_manifest)
    ssh/                     sshd host key

stdout is one JSON event per line (cron sends it to the container's stdout
for fly-log-shipper/Loki): `interval_import_start`, `interval_import`
(the worker's receipt), `interval_publish`, `interval_report`,
`interval_pending`, `interval_deadline`. Shared fields only: request IDs, months, codes, counts.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Iterator

HERE = Path(__file__).resolve().parent
PYTHONUTILS = Path(os.environ.get("INTERVAL_PYTHONUTILS", HERE / "pythonutils"))
SYNCTHING = Path(os.environ.get("SYNCTHING", "/var/syncthing"))
ROOT = Path(os.environ.get("INTERVAL_IMPORT_ROOT", SYNCTHING / "interval-import"))
SSH_USER = os.environ.get("INTERVAL_SSH_USER", "interval")
WORKER_APP = os.environ.get("INTERVAL_WORKER_APP", "simt-interval-import")
WORKER_MACHINE = os.environ.get("INTERVAL_WORKER_MACHINE", "8747092f104618")
MACHINES_API = os.environ.get("FLY_MACHINES_API", "https://api.machines.dev/v1")
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,200}$")
START_LOCK_WAIT = 60 * 60          # a download can hold the lock for a while
RECEIVE_LOCK_WAIT = 60
STALE_AFTER = 24 * 3600

sys.path.insert(0, str(PYTHONUTILS))
from intervals_import import import_manifest  # noqa: E402


def emit(event: str, **fields: Any) -> None:
    print(json.dumps({"event": event, **fields}, sort_keys=True), flush=True)


def now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


# ------------------------------------------------------------- filesystem


def d(name: str) -> Path:
    return ROOT / name


def fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_atomic(path: Path, text: str, mode: int = 0o644) -> None:
    """Write through a temporary name, fsync, rename, fsync the directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    with open(tmp, "w") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    fsync_dir(path.parent)


def write_json(path: Path, doc: Any) -> None:
    write_atomic(path, json.dumps(doc, indent=2, sort_keys=True) + "\n")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


@contextlib.contextmanager
def box_lock(wait: float) -> Iterator[bool]:
    """The box lock (shared with the downloads' `flock`); yields False on timeout."""
    ROOT.mkdir(parents=True, exist_ok=True)
    with open(d("box.lock"), "a") as fh:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(5)
        try:
            yield True
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def pending() -> str | None:
    try:
        rid = d("requests/pending").read_text().strip()
    except FileNotFoundError:
        return None
    return rid if ID_RE.match(rid) else None


def set_pending(rid: str) -> None:
    write_atomic(d("requests/pending"), rid + "\n")


def clear_pending() -> None:
    d("requests/pending").unlink(missing_ok=True)
    fsync_dir(d("requests"))


def site_rows() -> dict[str, dict[str, str]]:
    """site -> {folder, prefix, esco}, from the vendored sites.tsv."""
    out = {}
    for line in (PYTHONUTILS / "sites.tsv").read_text().splitlines():
        cols = line.split("\t")
        if not cols[0] or cols[0].startswith("#") or cols[0] == "site" or len(cols) < 5:
            continue
        out[cols[0]] = {"folder": cols[1], "prefix": cols[3], "esco": cols[4]}
    return out


# ------------------------------------------------------------------ init


def cmd_init(_: argparse.Namespace) -> int:
    for name in ("requests", "attempts", "publication", "abandoned", "manifests", "state"):
        d(name).mkdir(parents=True, exist_ok=True)
        os.chmod(d(name), 0o755)
    d("ssh").mkdir(parents=True, exist_ok=True)
    os.chmod(d("ssh"), 0o700)
    d("inbound").mkdir(parents=True, exist_ok=True)
    try:
        pw = pwd.getpwnam(SSH_USER)
        os.chown(d("inbound"), pw.pw_uid, pw.pw_gid)
    except KeyError:
        pass                                    # local tests without the user
    os.chmod(d("inbound"), 0o755)
    os.chmod(ROOT, 0o755)
    return 0


# ----------------------------------------------------------------- start


def previous_month(today: date | None = None) -> str:
    today = today or datetime.now(UTC).date()
    year, month = (today.year, today.month - 1) if today.month > 1 else (today.year - 1, 12)
    return f"{year:04d}-{month:02d}"


def start_machine() -> tuple[bool, int | None]:
    """POST .../machines/<id>/start with the start-only token."""
    token = os.environ.get("FLY_START_TOKEN", "").strip()
    if not token:
        return False, None
    url = f"{MACHINES_API}/apps/{WORKER_APP}/machines/{WORKER_MACHINE}/start"
    req = urllib.request.Request(url, data=b"", method="POST",
                                 headers={"Authorization": token})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return 200 <= resp.status < 300, resp.status
    except urllib.error.HTTPError as exc:
        return False, exc.code
    except (urllib.error.URLError, OSError):
        return False, None


def build_snapshot(month: str, sites: list[str] | None, accept: list[str],
                   trigger: str) -> dict[str, Any]:
    rows = site_rows()
    build = d("requests") / f".build-{datetime.now(UTC):%Y%m%dT%H%M%S%fZ}"
    cmd = [sys.executable, "-m", "intervals_import.run_monthly", "snapshot",
           "--month", month, "--trigger", trigger, "-o", str(build)]
    if sites:
        cmd += ["--sites", ",".join(sites)]
    for site in accept:
        cmd += ["--accept-partial", site]
    for site, r in rows.items():
        cmd += ["--replicas", f"{site}={SYNCTHING / r['folder'] / 'replicas'}"]
    env = {**os.environ, "PYTHONPATH": str(PYTHONUTILS)}
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env, cwd=PYTHONUTILS)
    try:
        result = json.loads(proc.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        result = {"status": "failed", "error": (proc.stderr or "no output")[-2000:]}
    if proc.returncode or result.get("status") != "ok":
        shutil.rmtree(build, ignore_errors=True)
        raise RuntimeError(result.get("error") or "snapshot failed")
    rid = result["request_id"]
    if not ID_RE.match(rid) or (d("requests") / rid).exists():
        shutil.rmtree(build, ignore_errors=True)
        raise RuntimeError(f"request id {rid!r} invalid or already used")
    for p in [build, *build.rglob("*")]:
        os.chmod(p, 0o755 if p.is_dir() else 0o644)
    os.rename(build, d("requests") / rid)
    fsync_dir(d("requests"))
    return result


def cmd_start(args: argparse.Namespace) -> int:
    trigger = "scheduled" if args.scheduled else "rerun"
    base = {"trigger": trigger}
    if args.retry:
        with box_lock(START_LOCK_WAIT) as locked:
            if not locked:
                emit("interval_import_start", **base, status="busy", code="box_lock_timeout")
                return 75
            rid = pending()
        if not rid:
            emit("interval_import_start", **base, status="failed", code="no_pending_request")
            return 1
        if args.request_id and args.request_id != rid:
            emit("interval_import_start", **base, status="failed", code="pending_differs",
                 request_id=args.request_id, pending=rid)
            return 1
        base.update(request_id=rid, retry=True)
    else:
        month = args.month or previous_month()
        if not MONTH_RE.match(month):
            emit("interval_import_start", **base, status="failed", code="bad_month")
            return 2
        base["month"] = month
        with box_lock(START_LOCK_WAIT) as locked:
            if not locked:
                emit("interval_import_start", **base, status="busy", code="box_lock_timeout")
                return 75
            taken = pending()
            if taken:
                emit("interval_import_start", **base, status="refused", code="slot_taken",
                     pending=taken)
                return 1
            try:
                result = build_snapshot(month, args.sites.split(",") if args.sites else None,
                                        args.accept_partial, trigger)
            except (RuntimeError, OSError) as exc:
                emit("interval_import_start", **base, status="failed", code="snapshot_failed",
                     error=str(exc)[:500])
                return 1
            set_pending(result["request_id"])
        base.update(request_id=result["request_id"], sites=result["sites"],
                    snapshot_digest=result["snapshot_digest"])
        emit("interval_import_start", **base, status="pending")
    if args.no_start:
        emit("interval_import_start", **base, status="ok", machine="not started (--no-start)")
        return 0
    ok, http = start_machine()
    emit("interval_import_start", **base, status="ok" if ok else "failed",
         code=None if ok else "machine_start_failed", http_status=http)
    return 0 if ok else 1


# --------------------------------------------------------------- receive


def install_outputs(bundle: Path, receipt: dict[str, Any]) -> list[str]:
    """Check every output against the receipt's hashes, then install them into
    each site's intervals/ through temporary names. Returns problems (and
    installs nothing) when any file is missing, mismatched or misnamed."""
    rows = site_rows()
    hashes: dict[str, dict[str, str]] = receipt.get("output_hashes") or {}
    problems = []
    if not hashes:
        problems.append("no output_hashes")
    for site, files in hashes.items():
        if site not in rows:
            problems.append(f"unknown site {site}")
            continue
        target = SYNCTHING / rows[site]["folder"] / "intervals"
        if not target.is_dir():
            problems.append(f"{site}: no intervals directory")
        for name, sha in files.items():
            if not NAME_RE.match(name) or not name.startswith(rows[site]["prefix"]):
                problems.append(f"{site}/{name}: bad name")
                continue
            p = bundle / "outputs" / site / name
            if not p.is_file() or sha256_file(p) != sha:
                problems.append(f"{site}/{name}: hash mismatch or missing")
    if problems:
        return problems
    for site, files in sorted(hashes.items()):
        target = SYNCTHING / rows[site]["folder"] / "intervals"
        for name in sorted(files):
            tmp = target / f".{name}.publishing"
            shutil.copyfile(bundle / "outputs" / site / name, tmp)
            with open(tmp, "rb") as fh:
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o644)
            os.replace(tmp, target / name)
        fsync_dir(target)
    return []


def write_manifests(rid: str, receipt: dict[str, Any]) -> int:
    rows = site_rows()
    snapshot = d("requests") / rid
    request = json.loads((snapshot / "request.json").read_text())
    n = 0
    for site in request["sites"]:
        m = import_manifest.build_manifest(site, request["month"],
                                           str(snapshot / rows[site]["folder"] / "replicas"),
                                           request_id=rid,
                                           snapshot_digest=request["snapshot_digest"])
        import_manifest.write_manifest(
            m, import_manifest.manifest_path(str(d("manifests")), site, request["month"]))
        n += 1
    return n


def receive_attempt(rid: str, attempt_dir: Path) -> None:
    attempt = attempt_dir.name
    bundle = d("attempts") / rid / attempt
    bundle.parent.mkdir(parents=True, exist_ok=True)
    if bundle.exists():
        bundle = bundle.with_name(f"{attempt}-{int(time.time())}")
    os.rename(attempt_dir, bundle)                    # out of the worker's reach first
    base: dict[str, Any] = {"request_id": rid, "attempt": attempt}
    try:
        receipt = json.loads((bundle / "receipt.json").read_text())
    except (OSError, ValueError):
        emit("interval_publish", **base, status="failed", code="receipt_invalid")
        return
    if receipt.get("request_id") != rid:
        emit("interval_publish", **base, status="failed", code="receipt_mismatch")
        return
    base.update(month=receipt.get("month"), trigger=receipt.get("trigger"))
    status = receipt.get("status")
    shared = {k: receipt[k] for k in ("status", "code", "stage", "warnings", "billing",
                                      "sites", "counts", "resent", "image_digest",
                                      "snapshot_digest") if k in receipt}
    emit("interval_import", **base, **shared)
    report = bundle / "report.txt"
    if report.is_file():
        emit("interval_report", **base, status=status,
             report=report.read_text(errors="replace")[:8000])
    slot = pending()
    published = d("publication") / rid / "published.json"
    if status in ("ok", "warn"):
        if slot != rid:
            emit("interval_publish", **base,
                 status="ok" if published.exists() else "failed",
                 code="already_published" if published.exists() else "not_pending",
                 pending=slot)
            return
        if (d("abandoned") / f"{rid}.json").exists():
            emit("interval_publish", **base, status="failed", code="request_abandoned")
            return
        problems = install_outputs(bundle, receipt)
        if problems:
            emit("interval_publish", **base, status="failed", code="outputs_mismatch",
                 counts={"problems": len(problems)})
            (bundle / "publish-problems.txt").write_text("\n".join(problems) + "\n")
            return
        manifests = write_manifests(rid, receipt)
        write_json(published, {"request_id": rid, "month": receipt.get("month"),
                               "trigger": receipt.get("trigger"), "attempt": bundle.name,
                               "output_hashes": receipt.get("output_hashes"),
                               "manifests": manifests, "published_at": now_iso()})
        clear_pending()
    elif status == "superseded":
        if slot == rid:
            write_json(d("publication") / rid / "superseded.json",
                       {"request_id": rid, "attempt": bundle.name, "closed_at": now_iso()})
            clear_pending()
            emit("interval_publish", **base, status="superseded", code="slot_closed")
    # failed, busy, dry_run, abandoned: the slot stays pending (retry or abandon)


def emit_publications() -> None:
    """interval_publish success for every publication not yet announced (the
    request ID is the deduplication key if a crash repeats one)."""
    for pub in sorted(d("publication").glob("*/published.json")):
        marker = pub.with_name("event-emitted")
        if marker.exists():
            continue
        rec = json.loads(pub.read_text())
        files = sum(len(f) for f in (rec.get("output_hashes") or {}).values())
        emit("interval_publish", status="ok", request_id=rec["request_id"],
             month=rec.get("month"), trigger=rec.get("trigger"), files=files,
             published_at=rec.get("published_at"))
        write_atomic(marker, now_iso() + "\n")


def report_stale_pending() -> None:
    rid = pending()
    if not rid:
        return
    age = time.time() - d("requests/pending").stat().st_mtime
    marker = d("state") / f"pending-logged-{datetime.now(UTC):%Y-%m-%d}"
    if age >= STALE_AFTER and not marker.exists():
        emit("interval_pending", status="stale", request_id=rid, age_hours=int(age // 3600))
        for old in d("state").glob("pending-logged-*"):
            old.unlink(missing_ok=True)
        write_atomic(marker, rid + "\n")


def cmd_receive(_: argparse.Namespace) -> int:
    with box_lock(RECEIVE_LOCK_WAIT) as locked:
        if not locked:
            return 0                                  # the next poll tries again
        cmd_init(_)
        for receipt in sorted(d("inbound").glob("*/*/receipt.json")):
            attempt_dir = receipt.parent
            rid = attempt_dir.parent.name
            if not ID_RE.match(rid) or not ID_RE.match(attempt_dir.name):
                continue                              # dot-names: uploads in progress
            receive_attempt(rid, attempt_dir)
        emit_publications()
        report_stale_pending()
    return 0


# --------------------------------------------------------------- abandon


def cmd_abandon(args: argparse.Namespace) -> int:
    rid = args.request_id
    with box_lock(START_LOCK_WAIT) as locked:
        if not locked:
            emit("interval_import_abandon", request_id=rid, status="busy")
            return 75
        record = d("abandoned") / f"{rid}.json"
        slot = pending()
        if slot != rid:
            done = record.exists()
            emit("interval_import_abandon", request_id=rid, status="ok" if done else "failed",
                 code="already_abandoned" if done else "not_pending", pending=slot)
            return 0 if done else 1
        if not record.exists():
            write_json(record, {"request_id": rid, "abandoned_at": now_iso(),
                                "intervals_committed": args.intervals_committed})
        clear_pending()
    emit("interval_import_abandon", request_id=rid, status="ok")
    return 0


def cmd_deadline(args: argparse.Namespace) -> int:
    """The missed-deadline check (design: "Reporting and alerts"): one
    `interval_deadline` event, status ok when the month has a scheduled
    publication, else missed. A publication after the deadline shows as
    ok with late=true when this runs again (or by its published_at)."""
    month = args.month or previous_month()
    found = []
    for pub in d("publication").glob("*/published.json"):
        try:
            rec = json.loads(pub.read_text())
        except (OSError, ValueError):
            continue
        if rec.get("month") == month and rec.get("trigger") == "scheduled":
            found.append(rec)
    if found:
        rec = min(found, key=lambda r: r.get("published_at") or "")
        emit("interval_deadline", status="ok", month=month, request_id=rec["request_id"],
             published_at=rec.get("published_at"))
        return 0
    emit("interval_deadline", status="missed", month=month, pending=pending())
    return 1


def cmd_status(_: argparse.Namespace) -> int:
    rid = pending()
    doc: dict[str, Any] = {"pending": rid}
    if rid:
        doc["pending_age_hours"] = round(
            (time.time() - d("requests/pending").stat().st_mtime) / 3600, 1)
        doc["attempts"] = sorted(p.name for p in (d("attempts") / rid).glob("*"))
        doc["inbound"] = sorted(p.name for p in (d("inbound") / rid).glob("*"))
    doc["published"] = sorted(p.parent.name for p in d("publication").glob("*/published.json"))[-5:]
    print(json.dumps(doc, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="box.py", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init")
    start = sub.add_parser("start")
    start.add_argument("--month")
    start.add_argument("--sites")
    start.add_argument("--accept-partial", action="append", default=[], metavar="SITE")
    start.add_argument("--scheduled", action="store_true", help="trigger=scheduled (cron)")
    start.add_argument("--retry", action="store_true",
                       help="start the worker again for the pending request")
    start.add_argument("--request-id", help="with --retry: the request expected to be pending")
    start.add_argument("--no-start", action="store_true",
                       help="take the slot but don't start the Machine")
    sub.add_parser("receive")
    ab = sub.add_parser("abandon")
    ab.add_argument("request_id")
    ab.add_argument("--intervals-committed", action="store_true",
                    help="as the runner's abandon reported (needs a follow-up request)")
    sub.add_parser("status")
    dl = sub.add_parser("deadline")
    dl.add_argument("--month", help="default: the previous month")
    args = parser.parse_args(argv)
    return {"init": cmd_init, "start": cmd_start, "receive": cmd_receive,
            "abandon": cmd_abandon, "status": cmd_status, "deadline": cmd_deadline}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
