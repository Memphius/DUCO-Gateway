#!/usr/bin/env bash
# Read-only local health report; no serial, MQTT or configuration writes.
set -euo pipefail
DIR=/opt/duco-gateway
SERVICE=duco-gateway.service
STATE=/var/lib/duco-gateway
printf 'Installed code: '
/usr/bin/python3 "$DIR/gateway.py" --version
grep -E '^(READ_DIAG_PATCH|READ_SCHEDULE_PATCH) =' "$DIR/gateway.py" || true
printf 'Enabled: '; systemctl is-enabled "$SERVICE" || true
printf 'Active: '; systemctl is-active "$SERVICE" || true
systemctl show "$SERVICE" -p MainPID -p NRestarts -p ActiveEnterTimestamp
for path in "$DIR/control-enabled" "$STATE/owned-boost.json" "$STATE/commissioning/pending.json" "$STATE/service-proposal.json" "$STATE/live-setpoints.json"; do
    if [[ -e "$path" ]]; then printf '%s: present\n' "$(basename "$path")"
    else printf '%s: absent\n' "$(basename "$path")"; fi
done
invocation=$(systemctl show -p InvocationID --value "$SERVICE")
if [[ -n "$invocation" && "$invocation" != 00000000000000000000000000000000 ]]; then
    sudo journalctl "_SYSTEMD_INVOCATION_ID=$invocation" --no-pager -o cat -n 100 |
        grep -E '^(INFO|WARNING|ERROR) (DUCO_READ_SCHEDULE|DUCO_READ_DIAG|MQTT verbonden|Geldige DUCO meting|Control ready|Boost preflight|Verified boost|Owned override released|AUTO recovery pending|Serial read retry|Optional DUCO diagnostic unavailable|Meetcyclus overgeslagen|Read-only service inventory|Read-only manual profile inventory|Manual profile inventory|Service proposal|Live service verification|Boost refused)' |
        tail -n 25 || true
fi
echo 'Verify fresh Home Assistant telemetry; a running service alone is not proof.'
