# Syncthing on Fly with Supercronic

An always-up Syncthing instance on Fly.io with Supercronic for running various scheduled jobs that write to shared folders.

This server serves 2 purposes:

- An always-up instance that Simtricity members can sync with at any time
- A store for downloads of profiles and other data produced by periodic job runs

## Architecture

- **Syncthing** (v2.2.0): File synchronization. Automatic binary upgrades are disabled so restarts use a version compatible with the persistent configuration.
- **Supercronic** (v0.2.43): Cron job scheduler with Prometheus metrics
- **Supervisord**: Process manager that keeps both services running

## File System on the Host

- `/var/syncthing` - Syncthing configuration and synced folders (persistent volume)
- `/supercronic/crontab` - Scheduled jobs configuration
- `/usr/local/bin` - Syncthing and Supercronic executables

## Health Checks & Self-Healing

The deployment includes multiple layers of health monitoring:

1. **Docker HEALTHCHECK**: Container-level health check every 30s
2. **Fly Syncthing TCP check**: Monitors port 22000 every 15s
3. **Fly Supercronic HTTP check**: Monitors `/health` on port 9746 every 30s
4. **Fly Syncthing API check**: Monitors `/rest/noauth/health` on port 8384 every 30s
5. **Supervisor autorestart**: Both services restart automatically if they crash

Failing health checks do not restart the Machine automatically; inspect the process and logs when a check is critical.

## Logs

Logs go to stdout which ends up on Papertrail at:
<https://my.papertrailapp.com/events?q=json.message.app%3Asimt-syncthing-with-cron>

TODO: These logs need to be parsed properly by our fly-log-shipper instance.

## Daily interval check

At 07:00 UTC, supercronic runs
`/app/interval-import/pythonutils/daily-interval-check.py`. It checks the HMCE
and WLCE replica files for two problems:

- **Late files:** new days for a meter in a month that has already been
  imported (`late_files`, `closing_read`), new or changed files for imported
  meter-days (`new_stream`, `changed_file`), and one `rerun_needed` line per
  site and month, e.g. "re-run hmce 2026-10".
- **Quiet meters:** a meter with no file for 3+ days. It's reported once when
  it goes quiet and once when it comes back (`quiet_meter`, `meter_back`). If
  most of a site goes quiet at once, one `site_quiet` line is printed instead.

The baseline for a month is the manifest of its last published import,
`/var/syncthing/interval-import/manifests/<site>/<YYYY-MM>.json`, which the
receiver writes. Months imported before manifests existed fall back to the
state file, `/var/syncthing/.interval-check/state.json`. On its first run the
check records what's there and reports no late files. Each difference is
reported once, until a newer import replaces the baseline.

The check is read-only and needs no DB. Each finding is one JSON line with
`"event":"interval_check"`. The job writes straight to the container's stdout
(`/proc/1/fd/1`), not through supercronic's logfmt wrapper, so the fields
reach Loki:

```logql
{fly_app_name="simt-syncthing-with-cron"} | json | event="interval_check"
```

To schedule a rerun the check asks for:
`python3 /app/interval-import/box.py start --month <YYYY-MM>`.
The code is in the vendored copy, so refresh it with
`interval-import/sync-from-pythonutils.sh`.

## Log in to the Host

```sh
fly ssh console -a simt-syncthing-with-cron
```

## Syncthing Administration

The admin GUI is needed to:

- Add / accept connections to new peers (Syncthing network "devices")
- Accept folders shared by a peer

The admin GUI can be accessed by setting up a proxy through WireGuard:

```sh
fly proxy 38384:8384 -a simt-syncthing-with-cron
```

Then locally open <http://127.0.0.1:38384/>

## Profile Downloads

Supercronic runs two cron jobs that download daily profile log CSVs from Emlite meters using `simt-emlite` (installed from PyPI). Downloads are written directly into the syncthing-managed replica folders so new CSVs are automatically synced to other nodes.

Two ESCOs are configured:

- **HMCE** (~55 meters) - runs every 2 hours on even hours (00:00, 02:00, 04:00, ...)
- **WLCE** (~35 meters) - runs every 2 hours on odd hours (01:00, 03:00, 05:00, ...)

The stagger ensures only one ESCO downloads at a time.

Each ESCO has a config file baked into the image at `/app/config/`. These are derived from the source configs in `simt-emlite/` with two changes: `rootfolder` points to the fly volume path (`/var/syncthing/<ESCO>/replicas`) and `enddate` is removed (defaults to today). The fixed `startdate=2025-11-01` means each run catches up any missed days since that date.

The downloader connects to meters via the gRPC mediator using mTLS certificates and looks up meter metadata from Supabase. All credentials are provided as Fly secrets (see below).

## Fly Setup (First Deployment)

```sh
fly apps create --name "simt-syncthing-with-cron" --org microgridfoundry
fly volumes create --region lhr --size 1 --count 1 --yes syncthing_files -a simt-syncthing-with-cron
fly ips allocate-v4 --shared -a simt-syncthing-with-cron
fly deploy
```

### Set Secrets

The profile downloader requires these environment variables set as Fly secrets:

```sh
fly secrets set -a simt-syncthing-with-cron \
    MEDIATOR_SERVER="..." \
    MEDIATOR_CLIENT_CERT="..." \
    MEDIATOR_CLIENT_KEY="..." \
    MEDIATOR_CA_CERT="..."
```

### Replica Folder Structure

The syncthing volume at `/var/syncthing` must contain the ESCO replica directories that the downloader writes into:

```txt
/var/syncthing/
  HMCE/replicas/    # HMCE profile CSVs land here
  WLCE/replicas/    # WLCE profile CSVs land here
```

These directories are created by syncthing when it accepts shared folders from peers. If deploying fresh, connect to the syncthing admin GUI (see above) and accept the HMCE and WLCE folder shares before the first cron run.

## Subsequent Deployments

```sh
fly deploy
```

## Monitoring

Check the app status:

```sh
fly status -a simt-syncthing-with-cron
fly checks list -a simt-syncthing-with-cron
```

View logs:

```sh
fly logs -a simt-syncthing-with-cron
```

## Interval import (box side)

The monthly interval import (design: `pythonutils/IntervalsImportProcess/design-scheduled-import-fly.md`)
runs on the worker app `simt-interval-import`. This box builds each request's
snapshot, starts the worker, and publishes its results. Everything lives under
`/var/syncthing/interval-import/`, which is outside the Syncthing shares:

| Path | What |
|---|---|
| `box.lock` | `flock` held by the profile downloads, snapshot builds, the receiver and abandon |
| `requests/pending` | the pending request ID (one slot) |
| `requests/<id>/` | the immutable snapshot (replicas, manifest, coverage, request.json) |
| `inbound/<id>/<attempt>/` | the worker's uploads |
| `attempts/<id>/<attempt>/` | each attempt, moved out of `inbound/` before it is checked |
| `publication/<id>/` | `published.json`, `event-emitted` |
| `abandoned/<id>.json`, `manifests/<site>/<month>.json`, `ssh/` | abandon records, daily-check baselines, sshd host key |

Commands (`fly ssh console -a simt-syncthing-with-cron`):

```sh
python3 /app/interval-import/box.py status
python3 /app/interval-import/box.py start --month 2026-11          # snapshot, take the slot, start the worker
python3 /app/interval-import/box.py start --month 2026-11 --sites wlce [--accept-partial hmce]
python3 /app/interval-import/box.py start --retry [--request-id ID] # start the worker again
python3 /app/interval-import/box.py receive                         # what the */5 cron runs
python3 /app/interval-import/box.py abandon ID [--intervals-committed]
python3 /app/interval-import/box.py deadline [--month 2026-11]       # what the 09:00-on-the-4th cron runs
```

Each command prints one JSON event per line. A new request is refused while
another is pending. A failed attempt keeps the slot pending: retry it, or
abandon it after the worker has stopped. For a DB-side abandon, run
`run-monthly abandon` from a laptop first.

The receiver publishes only a success receipt for the pending request, after
checking every output's SHA-256. It installs the CSVs into
`<ESCO>/intervals/` through temporary names, which Syncthing then
distributes. It then writes the daily-check manifest and `published.json`,
and frees the slot. A mismatch keeps the slot pending.

`interval-sshd` listens on the Machine's private 6PN address on port 2222
only, and has no Fly service. The worker's two keys (`interval-import/authorized_keys`)
are forced to `rrsync`:
- read-only on `requests/`;
- write-only, without delete, on `inbound/`;
- both only from `fdaa:1b:d2fd::/48`.

The host key is generated on the volume at first start and logged as
`interval-import sshd host key: ...`. The worker's `BOX_KNOWN_HOSTS` secret
pins it.

`FLY_START_TOKEN` (secret) can only start, stop and signal the worker Machine.
Its caveats are in the pythonutils import README, "Fly worker".

`interval-import/pythonutils/` is a copy of the stdlib-only snapshot,
manifest and daily-check code. Refresh it with `interval-import/sync-from-pythonutils.sh`,
never by editing the copies.

At 09:00 UTC on the 4th, `box.py deadline` logs one `interval_deadline` event:
`ok` if the previous month has a scheduled publication, else `missed`.
Grafana alerts on `missed` (simt-monitoring, "Interval import" rules).

The scheduled start runs at 06:30 UTC on the 4th (`30 6 4 * *`) for the
previous month. It was enabled after the production trial on 2026-12-18.
