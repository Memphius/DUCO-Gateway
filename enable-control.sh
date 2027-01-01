#!/usr/bin/env bash
# Explicitly opt into/out of experimental control. No ventilation writes here.
set -euo pipefail
umask 077
DIR=/opt/duco-gateway
SERVICE=duco-gateway.service
FLAG=$DIR/control-enabled
[[ $(id -u) != 0 ]] || { echo "Run as the existing Pi service account."; exit 1; }
[[ $# == 1 && ( $1 == --enable || $1 == --enable-high || $1 == --enable-high-98 || $1 == --disable ) ]] || {
    echo "Usage: bash enable-control.sh --enable|--enable-high|--enable-high-98|--disable"; exit 1; }
sudo -v
[[ $(systemctl show -p User --value "$SERVICE") == "$(id -un)" ]] || {
    echo "STOP: service account does not match."; exit 1; }
grep -q '^VERSION = "1.1.6"$' "$DIR/gateway.py" || {
    echo "STOP: installed gateway is not v1.1.6."; exit 1; }
[[ -d /var/lib/duco-gateway && -w /var/lib/duco-gateway ]] || {
    echo "STOP: persistent state directory unavailable."; exit 1; }
exec 9>/var/lib/duco-gateway/commissioning.lock
flock -n 9 || { echo "STOP: commissioning in progress."; exit 1; }
if [[ $1 == --disable ]]; then
    sudo rm -f -- "$FLAG"
    sudo systemctl restart "$SERVICE"
    echo "Control disabled; owned override recovery remains enabled."
    if sudo test -e /var/lib/duco-gateway/owned-boost.json; then
        echo "WARNING: AUTO recovery still pending; inspect the journal and restore locally."
    fi
    exit 0
fi
systemctl is-active --quiet "$SERVICE"
systemctl show -p StateDirectory --value "$SERVICE" | grep -qw duco-gateway || {
    echo "STOP: persistent state directory not configured."; exit 1; }
[[ -d /var/lib/duco-gateway && -w /var/lib/duco-gateway ]] || {
    echo "STOP: persistent state directory unavailable."; exit 1; }
if sudo test -e /var/lib/duco-gateway/owned-boost.json; then
    echo "STOP: earlier owned override needs recovery."; exit 1
fi
if sudo test -e /var/lib/duco-gateway/commissioning/pending.json; then
    echo "STOP: pending commissioning transaction; inspect or restore first."; exit 1
fi
echo "Experimental: abrupt Pi power loss or disconnected USB can leave a boost active."
echo "Only enable for supervised live testing. No boost starts automatically.
SERVICE setpoint edits can now write a verified live setting; persistent save requires separate confirmation in HA."
if [[ $1 == --enable-high-98 ]]; then
    echo "Up to 98% requires completion of 90% stage and qualified physical airflow/installation verification at the requested limit."
    read -r -p "Type ENABLE HIGH 98 to confirm those conditions: " answer </dev/tty
    [[ $answer == 'ENABLE HIGH 98' ]] || { echo "Cancelled."; exit 1; }
elif [[ $1 == --enable-high ]]; then
    echo "85–90% preview requires verified airflow and permitted installation limits. Follow the local commissioning procedure first."
    read -r -p "Type ENABLE HIGH 90 to confirm those conditions: " answer </dev/tty
    [[ $answer == 'ENABLE HIGH 90' ]] || { echo "Cancelled."; exit 1; }
else
    read -r -p "Type ENABLE to enable MQTT boost controls: " answer </dev/tty
    [[ $answer == ENABLE ]] || { echo "Cancelled."; exit 1; }
fi
ok=0
rollback() {
    rc=$?
    trap - EXIT INT TERM
    if [[ $ok == 0 ]]; then
        sudo rm -f -- "$FLAG"
        sudo systemctl restart "$SERVICE" || echo "STOP: restart/recovery needs local attention."
        echo "Control not validated; opt-in withdrawn."
    fi
    exit "$rc"
}
trap rollback EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
if [[ $1 == --enable-high-98 ]]; then
    sudo install -o root -g root -m 0644 /dev/null "$FLAG"
    printf 'HIGH 98\n' | sudo tee "$FLAG" >/dev/null
elif [[ $1 == --enable-high ]]; then
    sudo install -o root -g root -m 0644 /dev/null "$FLAG"
    printf 'HIGH 90\n' | sudo tee "$FLAG" >/dev/null
else
    sudo install -o root -g root -m 0644 /dev/null "$FLAG"
fi
sudo systemctl restart "$SERVICE"
invocation=$(systemctl show -p InvocationID --value "$SERVICE")
[[ -n "$invocation" && "$invocation" != 00000000000000000000000000000000 ]]
for attempt in $(seq 1 45); do
    if systemctl is-active --quiet "$SERVICE" &&
        sudo journalctl "_SYSTEMD_INVOCATION_ID=$invocation" --no-pager -o cat | grep -F 'Control ready: supported board in AUTO, no override' >/dev/null &&
        sudo journalctl "_SYSTEMD_INVOCATION_ID=$invocation" --no-pager -o cat | grep -F 'Geldige DUCO meting; HA sensoren online' >/dev/null; then
        ok=1
        break
    fi
    sleep 2
done
[[ $ok == 1 ]] || { echo "STOP: supported board, AUTO and MQTT not jointly confirmed."; exit 1; }
echo "Control ready. Use HA to start a supervised boost; current ventilation remains AUTO."
sudo journalctl "_SYSTEMD_INVOCATION_ID=$invocation" -n 15 --no-pager
