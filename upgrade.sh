#!/usr/bin/env bash
# Upgrade only the gateway code, preserving service, MQTT credentials and device identity.
set -euo pipefail
umask 077
DIR=/opt/duco-gateway
SERVICE=duco-gateway.service
DROP=/etc/systemd/system/duco-gateway.service.d/30-control-state.conf
SRC=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
[[ $(id -u) != 0 ]] || { echo "Run as the existing Pi service account."; exit 1; }
sudo -v
[[ $(systemctl show -p User --value "$SERVICE") == "$(id -un)" ]] || { echo "STOP: service account does not match."; exit 1; }
[[ -r "$DIR/config.json" && -r "$DIR/gateway.py" ]] || { echo "STOP: existing installation missing or inaccessible."; exit 1; }
systemctl is-enabled "$SERVICE" >/dev/null
[[ $# == 0 ]] || { echo "Usage: bash upgrade.sh"; exit 1; }
if [[ -d /var/lib/duco-gateway ]]; then
    exec 9>/var/lib/duco-gateway/commissioning.lock
    flock -n 9 || { echo "STOP: commissioning or control opt-in in progress."; exit 1; }
fi
if [[ -e /var/lib/duco-gateway/live-setpoints.json || -L /var/lib/duco-gateway/live-setpoints.json ]]; then
    echo "STOP: resolve the live service transaction in HA before separate maintenance."; exit 1
fi

if sudo test -e "$DIR/control-enabled"; then
    echo "STOP: disable active control before upgrading (see README)."; exit 1
fi
if sudo test -e /var/lib/duco-gateway/owned-boost.json; then
    echo "STOP: pending/active boost. Restore AUTO first and retry."; exit 1
fi

if sudo test -e /var/lib/duco-gateway/commissioning/pending.json; then
    echo "STOP: pending commissioning transaction; resolve before upgrade."; exit 1
fi

/usr/bin/python3 - "$SRC/gateway.py" <<'PY'
import ast, sys
with open(sys.argv[1], encoding="utf-8") as f:
    ast.parse(f.read())
PY
backup=$(sudo mktemp -d "$DIR/rollback-XXXXXX")
sudo cp -a -- "$DIR/gateway.py" "$backup/gateway.py"
had_drop=0
if sudo test -e "$DROP"; then
    sudo cp -a -- "$DROP" "$backup/control-state.conf"
    had_drop=1
fi
drop_changed=0
stopped=0
changed=0
done_ok=0
rollback() {
    rc=$?
    trap - EXIT INT TERM
    if [[ $done_ok == 0 && $stopped == 1 ]]; then
        echo "Upgrade interrupted or not validated; restoring previous service."
        sudo systemctl stop "$SERVICE" || true
        if [[ $changed == 1 ]]; then
            sudo cp -a -- "$backup/gateway.py" "$DIR/gateway.py.rollback"
            sudo mv -f -- "$DIR/gateway.py.rollback" "$DIR/gateway.py"
        fi
        if [[ $drop_changed == 1 ]]; then
            if [[ $had_drop == 1 ]]; then sudo cp -a "$backup/control-state.conf" "$DROP"
            else sudo rm -f -- "$DROP"; fi
            sudo systemctl daemon-reload
        fi
        sudo systemctl start "$SERVICE" || echo "STOP: previous service needs manual start."
    fi
    exit "$rc"
}
trap rollback EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
stopped=1
sudo systemctl stop "$SERVICE"
# An ownership marker created just before stop must not be stranded by rollback.
if sudo test -e /var/lib/duco-gateway/owned-boost.json; then
    echo "STOP: recovery not confirmed; restarting existing gateway."; exit 1
fi
/usr/bin/python3 "$SRC/gateway.py" "$DIR/config.json" --preflight
group=$(stat -c %G "$DIR/gateway.py")
sudo install -o root -g "$group" -m 0640 "$SRC/gateway.py" "$DIR/gateway.py.new"
changed=1
sudo mv -f -- "$DIR/gateway.py.new" "$DIR/gateway.py"
sudo mkdir -p -- "$(dirname "$DROP")"
drop_changed=1
printf '[Service]\nStateDirectory=duco-gateway\nStateDirectoryMode=0700\nTimeoutStopSec=60\n' | sudo tee "$DROP" >/dev/null
sudo systemctl daemon-reload
sudo systemctl start "$SERVICE"
invocation=$(systemctl show -p InvocationID --value "$SERVICE")
[[ -n "$invocation" && "$invocation" != 00000000000000000000000000000000 ]]
for attempt in $(seq 1 36); do
    if systemctl is-active --quiet "$SERVICE" &&
        sudo journalctl "_SYSTEMD_INVOCATION_ID=$invocation" --no-pager -o cat | grep -F 'Geldige DUCO meting; HA sensoren online' >/dev/null; then
        done_ok=1
        break
    fi
    sleep 2
done
[[ $done_ok == 1 ]] || { echo "STOP: new service did not publish a validated measurement."; exit 1; }
echo "Upgrade OK; backup: $backup/gateway.py"
echo "MQTT configuration and base unit preserved. State-directory drop-in installed. Check HA discovery and live updates. Active control stays disabled unless explicitly enabled."
sudo journalctl "_SYSTEMD_INVOCATION_ID=$invocation" -n 15 --no-pager
