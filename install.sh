#!/usr/bin/env bash
# Install gateway (read-only by default) on the local Raspberry Pi; never modify a prior install.
set -euo pipefail
umask 077
if [[ $(id -u) == 0 ]]; then
    echo "Run this installer as the regular Raspberry Pi account, not root."; exit 1
fi
SRC=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
DIR=/opt/duco-gateway
UNIT=/etc/systemd/system/duco-gateway.service
ACCOUNT=$(id -un)
GROUP=$(id -gn)
[[ $ACCOUNT =~ ^[a-zA-Z0-9_][a-zA-Z0-9_-]*$ ]] || { echo "Unsupported service account name."; exit 1; }
sudo -v
if sudo test -e "$DIR" || sudo test -e "$UNIT"; then
    echo "STOP: existing installation detected. Nothing overwritten."; exit 1
fi
if ! id -nG | tr ' ' '\n' | grep -qx dialout; then
    echo "STOP: installing account needs dialout access."; exit 1
fi
shopt -s nullglob
ports=(/dev/serial/by-id/usb-Silicon_Labs_CP2102N_USB_to_UART_Bridge_Controller_*-if00-port0)
if [[ ${#ports[@]} -ne 1 || ! -c "${ports[0]}" || ! -r "${ports[0]}" || ! -w "${ports[0]}" ]]; then
    echo "STOP: expected exactly one accessible CP2102N USB UART."; exit 1
fi
/usr/bin/python3 -c 'import serial, paho.mqtt.client'
stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT
/usr/bin/python3 - "$stage/config.json" "${ports[0]}" <<'PY'
import getpass
import ipaddress
import json
import sys
with open("/dev/tty", "r") as tty:
    def prompt(label):
        print(label, end="", flush=True)
        return tty.readline().strip()
    broker = str(ipaddress.IPv4Address(prompt("Local MQTT broker IPv4: ")))
    port = int(prompt("MQTT TCP port [1883]: ") or "1883")
    if not 1 <= port <= 65535:
        raise SystemExit("Invalid TCP port")
    username = prompt("MQTT username: ")
password = getpass.getpass("MQTT password: ")
if not username or not password:
    raise SystemExit("STOP: empty MQTT credentials")
with open(sys.argv[1], "w", encoding="utf-8") as f:
    json.dump(dict(broker=broker, port=port, username=username,
                   password=password, serial=sys.argv[2]), f)
PY
/usr/bin/python3 "$SRC/gateway.py" "$stage/config.json" --preflight
cat > "$stage/duco-gateway.service" <<UNIT
[Unit]
Description=DUCO Gateway MQTT v1.1.6
After=network.target

[Service]
Type=simple
User=$ACCOUNT
Group=$GROUP
SupplementaryGroups=dialout
ExecStart=/usr/bin/python3 -u /opt/duco-gateway/gateway.py /opt/duco-gateway/config.json
Restart=on-failure
RestartSec=10
TimeoutStopSec=60
StateDirectory=duco-gateway
StateDirectoryMode=0700
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
UMask=0077

[Install]
WantedBy=multi-user.target
UNIT
# Recheck before writing. Make the install directory atomically; do not overwrite.
if sudo test -e "$DIR" || sudo test -e "$UNIT"; then
    echo "STOP: existing installation detected."; exit 1
fi
sudo mkdir -m 0750 "$DIR"
sudo chgrp "$GROUP" "$DIR"
sudo install -o root -g "$GROUP" -m 0640 "$SRC/gateway.py" "$DIR/gateway.py"
sudo install -o root -g "$GROUP" -m 0640 "$stage/config.json" "$DIR/config.json"
sudo install -o root -g root -m 0644 "$stage/duco-gateway.service" "$UNIT"
sudo systemctl daemon-reload
sudo systemctl enable --now duco-gateway.service
invocation=$(systemctl show -p InvocationID --value duco-gateway.service)
ok=0
for attempt in $(seq 1 36); do
    if [[ -n "$invocation" && "$invocation" != 00000000000000000000000000000000 ]] &&
        systemctl is-active --quiet duco-gateway.service &&
        sudo journalctl "_SYSTEMD_INVOCATION_ID=$invocation" --no-pager -o cat | grep -F 'Geldige DUCO meting; HA sensoren online' >/dev/null; then
        ok=1
        break
    fi
    sleep 2
done
[[ $ok == 1 ]] || { echo "STOP: installation exists but fresh MQTT telemetry was not confirmed. Inspect health.sh; configuration is preserved."; exit 1; }
sudo journalctl -u duco-gateway.service -n 15 --no-pager
echo "Check Home Assistant MQTT discovery. A running service is not yet a full end-to-end proof."
