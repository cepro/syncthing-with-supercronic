#!/bin/sh
# Start the interval import sshd (supervisord). Creates the interval-import
# directories, and the persistent host key on first start; listens only on the
# Machine's 6PN address (INTERVAL_SSHD_LISTEN overrides it for local tests).
set -eu
python3 /app/interval-import/box.py init
key=/var/syncthing/interval-import/ssh/ssh_host_ed25519_key
if [ ! -f "$key" ]; then
  ssh-keygen -q -t ed25519 -N '' -C simt-syncthing-with-cron-interval-import -f "$key"
fi
echo "interval-import sshd host key: $(ssh-keygen -l -f "$key.pub")"
listen="${INTERVAL_SSHD_LISTEN:-}"
if [ -z "$listen" ]; then
  addr=$(awk '$2 == "fly-local-6pn" { print $1; exit }' /etc/hosts)
  [ -n "$addr" ] || { echo "start-sshd: no fly-local-6pn address in /etc/hosts" >&2; exit 1; }
  listen="[$addr]:2222"
fi
mkdir -p /run/sshd
exec /usr/sbin/sshd -D -e -f /app/interval-import/sshd_config -o "ListenAddress=$listen"
