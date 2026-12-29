#!/usr/bin/env bash
# Upgrade only the gateway code, preserving service, MQTT credentials and device identity.
set -euo pipefail
umask 077
DIR=/opt/duco-gateway
SERVICE=duco-gateway.service
SRC=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
[[ $(id -u) != 0 ]] || { echo "Run as the existing Pi service account."; exit 1; }
sudo -v
[[ $(systemctl show -p User --value "$SERVICE") == "$(id -un)" ]] || { echo "STOP: service account does not match."; exit 1; }
[[ -r "$DIR/config.json" && -r "$DIR/gateway.py" ]] || { echo "STOP: existing installation missing or inaccessible."; exit 1; }
systemctl is-enabled "$SERVICE" >/dev/null
/usr/bin/python3 - "$SRC/gateway.py" <<'PY'
import ast, sys
with open(sys.argv[1], encoding="utf-8") as f:
    ast.parse(f.read())
PY
backup=$(sudo mktemp -d "$DIR/rollback-XXXXXX")
sudo cp -a -- "$DIR/gateway.py" "$backup/gateway.py"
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
        sudo systemctl start "$SERVICE" || echo "STOP: previous service needs manual start."
    fi
    exit "$rc"
}
trap rollback EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
stopped=1
sudo systemctl stop "$SERVICE"
/usr/bin/python3 "$SRC/gateway.py" "$DIR/config.json" --preflight
group=$(stat -c %G "$DIR/gateway.py")
sudo install -o root -g "$group" -m 0640 "$SRC/gateway.py" "$DIR/gateway.py.new"
changed=1
sudo mv -f -- "$DIR/gateway.py.new" "$DIR/gateway.py"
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
echo "MQTT configuration and systemd service preserved. Check HA discovery and live updates."
sudo journalctl "_SYSTEMD_INVOCATION_ID=$invocation" -n 15 --no-pager
