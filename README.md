# Syncthing on Fly with Supercronic

An always-up Syncthing instance on Fly.io with Supercronic for running various scheduled jobs that write to shared folders.

This server serves 2 purposes:

- An always-up instance that Simtricity members can sync with at any time
- A store for downloads of profiles and other data produced by periodic job runs

## Architecture

- **Syncthing** (v2.1.5): File synchronization. Automatic binary upgrades are disabled so restarts use a version compatible with the persistent configuration.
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

At 07:00 UTC, supercronic runs `/app/interval-check/daily-interval-check.py`.
It looks at the HMCE and WLCE replica files for two problems:

- **Late files:** new days for a meter in a month that has already been
  imported. These come with a `rerun_needed` line, e.g. "re-run hmce 2026-10".
- **Quiet meters:** a meter that has had no file for 3+ days. It's reported
  once when it goes quiet and once when it comes back. If most of a site goes
  quiet at once, one `site_quiet` line is printed instead.

It is read-only and needs no DB. Each finding is one JSON line with
`"event":"interval_check"`. The job writes its stdout straight to the
container's stdout (`/proc/1/fd/1`), so the lines reach Loki as JSON with their
own fields. If the output went through supercronic, it would be wrapped in
supercronic's logfmt.

```logql
{fly_app_name="simt-syncthing-with-cron"} | event="interval_check"
```

Its state is kept in `/var/syncthing/.interval-check/state.json`. The first run
only records what's there and reports no late files.

The code is maintained in `pythonutils/IntervalsImportProcess`. Don't edit the
copies in `interval-check/` here. To update them, run
`interval-check/sync-from-pythonutils.sh`, then rebuild and deploy. When a site
is added to `sites.tsv`, re-sync as well.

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
