#!/usr/bin/env bash
# Use the installed account; exclusive serial ownership; restore monitoring on exit.
set -euo pipefail
umask 077
DIR=/opt/duco-gateway
SERVICE=duco-gateway.service
SRC=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
[[ $(id -u) != 0 ]] || { echo "Run as regular service account."; exit 1; }
[[ ( $# == 1 && ( $1 == --inspect || $1 == --restore || $1 == --finish || $1 == --accept-baseline || $1 == --accept || $1 == --apply-proposal ) ) || ( $# == 2 && $1 == --set && $2 =~ ^[0-9]+$ ) ]] || {
    echo "Usage: bash commission.sh --inspect|--set PERCENT|--restore|--finish|--accept-baseline|--accept|--apply-proposal"; exit 1; }
sudo -v
[[ $(systemctl show -p User --value "$SERVICE") == "$(id -un)" ]] || { echo "STOP: account mismatch."; exit 1; }
cmp -s "$SRC/gateway.py" "$DIR/gateway.py" || { echo "STOP: installed gateway does not match this release."; exit 1; }
[[ ! -e "$DIR/control-enabled" && ! -e /var/lib/duco-gateway/owned-boost.json ]] || {
    echo "STOP: disable boost control and verify AUTO recovery first."; exit 1; }
systemctl is-active --quiet "$SERVICE"
# Serialize maintenance commands. The serial port also has exclusive access.
exec 9>/var/lib/duco-gateway/commissioning.lock
flock -n 9 || { echo "STOP: another commissioning operation is active."; exit 1; }
if [[ -e /var/lib/duco-gateway/live-setpoints.json || -L /var/lib/duco-gateway/live-setpoints.json ]]; then
    echo "STOP: resolve the live service transaction in HA before separate maintenance."; exit 1
fi

restart() {
    rc=$?
    trap - EXIT INT TERM
    if ! sudo systemctl start "$SERVICE"; then
        echo "STOP: restart monitoring manually."; exit 1
    fi
    echo "Read-only monitoring restarted; verify fresh HA measurements."
    exit "$rc"
}
trap restart EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
sudo systemctl stop "$SERVICE"
[[ ! -e "$DIR/control-enabled" && ! -e /var/lib/duco-gateway/owned-boost.json ]] || {
    echo "STOP: boost state changed."; exit 1; }
/usr/bin/python3 -u "$SRC/commission.py" "$@"
