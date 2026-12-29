# DUCO Gateway (Raspberry Pi)

**v1.0.0 — complete local MQTT gateway, monitoring, diagnostics, supervised boost control and reversible commissioning. Default maximum remains 80%; staged opt-ins support up to 98%.** An independent Python bridge for
a DucoBox Silent and Home Assistant via local MQTT. This is not an official DUCO
product. No Internet or cloud service is needed during operation.

## Hardware and prerequisites

- Raspberry Pi Zero / Zero W / Zero WH or Linux with Python 3 and systemd.
- A compatible DUCO service USB cable (CP210x USB-UART), connected to the box.
- Python modules `pyserial` and `paho-mqtt` (on Debian/Raspberry Pi OS usually
  `python3-serial` and `python3-paho-mqtt`; install them before isolating the Pi).
- An MQTT broker reachable on the LAN, with authentication and write access to
  `duco/gateway/#` and its Home Assistant discovery topics
  `homeassistant/{sensor,number,select,button}/duco_gateway/#`. If active
  control is enabled, the bridge additionally needs subscription/read permission
  on `duco/gateway/control/set/+`; Home Assistant needs publish permission there.
- The installing account must be in the `dialout` group and have sudo rights.

Only **one gateway instance per MQTT broker** is supported in this release.
The USB port must not be in use by another application.

## Installation

Download this repository or clone it on an Internet-connected computer, and copy
the files to the Pi if the Pi is isolated. From its terminal, run:

```sh
bash install.sh
```

The installer asks for a local broker IPv4 address, port and MQTT credentials;
it validates dependencies, serial reads and authentication before installing
the systemd service. Password input is hidden. Credentials are stored in a
restricted local configuration file, never in the Git repository. The systemd
service starts automatically after a reboot.

An existing service is not overwritten by the installer.

## Upgrade from 0.1.x–0.7.x

Copy the new repository to a separate directory on the Pi, then run:

```sh
bash upgrade.sh
```

The upgrade stops only the gateway, runs a preflight with the existing
configuration, backs up the old Python file, installs a systemd state-directory drop-in, and starts the new code. If a
validated measurement is not published within the bounded startup check,
the old code and prior drop-in are restored and restarted. MQTT settings, base systemd unit,
serial path, discovery identifiers and all existing entity IDs stay intact.
The old systemd description may still show v0.1.x; check the MQTT device
software version for the actual running release. No Internet or new packages
are required on the Pi. Disable active control and confirm no pending recovery before future upgrades.

To check the active service:

```sh
systemctl status duco-gateway.service
sudo journalctl -u duco-gateway.service -n 30 --no-pager
```

## Home Assistant

When the MQTT integration is configured, discovery creates a device with eight
sensors: relative humidity, temperature, actual and filtered fan RPM, requested
ventilation percentage, humidity demand, ventilation mode and remaining
manual-mode countdown. The gateway publishes fresh readings about every 30 seconds (about 5–10 seconds during an active boost). Six additional
diagnostic entities show firmware, board type, core status, detected read
commands, serial retry count and failed measurement cycles (counters since
process start). Optional firmware diagnostics are refreshed at most every
15 minutes on success; missing diagnostics are shown as unknown and retried
after two minutes. No hardware identifiers are published.

- MQTT discovery configuration and availability are retained; measurements and commands are not.
- MQTT reconnect and USB read failure handling are automatic. The serial
  connection stays open and one failed cycle is retried with a reopened UART.
  Only after both attempts fail is telemetry marked offline. No stale reading
  is republished as a new measurement.
- No hardware serial numbers or raw diagnostic logs are published.
- In read-only mode the bridge sends the allowlisted measurements and read-only
  diagnostics. The only exception is recovery of a previously owned boost.
- Active mode adds only the verified node-1 override and release commands.
  No calibration, reset, installer or persistent DUCO settings are changed.
- The original ventilation and humidity control remain independent of HA
  outside an override. A higher observed humidity demand cancels a boost.

MQTT uses the configured local TCP listener, not TLS.
Use network segmentation and dedicated broker credentials. Do not forward
MQTT or SSH ports to the Internet.

## Supervised active control

**Before enabling:** a serial override is not a native timed command.
The box reports AUTO and countdown zero even with an active override. The
gateway implements its own monotonic timer. A complete Pi power loss, USB
disconnection or persistent UART fault can leave the override in effect until
the Pi and UART recover. There is no proven hardware watchdog or native expiry.
Do not use active mode unsupervised until failure behavior has been validated
on the particular box. Default read-only installation remains supported.

Enable only after upgrading successfully:

```sh
bash enable-control.sh --enable
```

Type ENABLE when prompted. The script starts the gateway without starting a
boost and checks the corresponding systemd invocation for supported hardware,
AUTO/no override and fresh MQTT telemetry. It withdraws opt-in if the checks
fail. The control flag is local, root-owned, and does not change broker
credentials. Disable with:

```sh
bash enable-control.sh --disable
```

Home Assistant discovery adds two settings (boost percentage 20% to the verified
ceiling, in 1% steps; duration 15, 30 or 60 minutes), Start ventilation boost
and Restore AUTO. Values above 60% are limited to 15-minute supervised previews.
Defaults are 40% and 15 minutes; settings alone never change fan speed. The
chosen range is an initial software limit, not a claim that all values have
been tested on this model. Commands are accepted only from a live MQTT
session, are not retained, and must be fresh. MQTT v3.1.1 cannot distinguish
a live publisher using RETAIN from a live non-retained publication; restrict
command-topic access and do not publish retained commands. Reconnected retained
deliveries are discarded. Retriggering or changing settings during an owned
boost is rejected; no automatic restart of an interrupted boost.

Four additional sensors report control status, software boost seconds
remaining, the raw box override field (255 means no override), and the last
verified boost ceiling. The original
mode and countdown remain the real box values, even during boost. Names and
unique IDs of the original 14 sensors do not change.

The gateway supports **only** a known board/software pair for active control,
DUCO BMB-BASIC 2V3 / 14033.5.4.0; it checks identity, core status and a fresh
AUTO baseline with no override or countdown before writing. It will not start
if the requested percentage is at or below current ventilation/demand.
It writes a durable owned-boost marker containing only a local hash of the physical board identity and the requested percentage before issuing the override and
checks the box's override and target fields afterwards. A write acknowledgement
alone is not success. v0.3.1 allows up to six read-only confirmation attempts
within an eight-second window (one in-progress UART read can overrun it).
Both override and target must match, AUTO and countdown zero must remain
confirmed, and an incompatible/manual/higher-demand response cancels the
attempt. There is no repeated boost write. Release requires two consecutive
readbacks of override 255 before forgetting ownership. The logs show only
numeric command feedback and mode, not hardware identifiers. Expiry, MQTT session loss, higher humidity demand,
manual AUTO request, serial failure or service stop trigger recovery.
The service tries to release its own override even without MQTT and on
startup before accepting commands. An unrelated override value is not cleared.
A physical control that happens to request the same override value cannot be
distinguished from the gateway's own command. If recovery cannot be confirmed,
the marker stays and further boosts are blocked while recovery is retried.
USB and MQTT reconnection delays are not hard real-time guarantees.

To validate under supervision: start a 40% boost, verify actual fan RPM
and override 40, press Restore AUTO and check override 255 and falling RPM.
Then validate 15-minute expiry, controlled service restart during boost,
broker disconnection and USB recovery separately. Do not disconnect the
DUCO service cable while the box is powered if the cable's hardware
instructions prohibit it. If the gateway reports recovery pending, leave the
Pi running, check the serial connection and read the journal; do not delete the
marker. If needed, use the known supervised serial release procedure from a
local terminal after stopping the gateway, verify `Network` shows override
255, and restart the gateway to reconcile the marker.

## Service and commissioning inventory

Read-only inventory is available over MQTT independently of active control. No raw remote console, calibration start or factory reset is exposed.

For the known Silent board/firmware, after identity and core health checks,
the gateway reads FanParaGet, SensorCtrlParaGet and VentCtrlParaGet, one
group per regular idle measurement. It skips groups during owned boost,
manual mode, pending commands or a serial fault. A new complete capture is
attempted at most every 15 minutes; incomplete reads retry after two minutes.
The captured timestamp and archival timestamp are separate. Parameters from
an earlier connection are never treated as a fresh capture. Nine diagnostic
MQTT sensors show maximumstand, maximum fan output, minimum speed setting,
auto calibration (0/1), humidity/CO2 setpoints, count, capture time and archive
time. These are stored firmware settings, **not** measured airflow, nor proof
that a particular value is safe to change. Stale data expires; an incomplete
or unfamiliar parameter group is not invented.

A complete capture archives 45 recognised values from the three supported
groups under `/var/lib/duco-gateway/service-inventory/inventory-*.json`.
Files are private, immutable by the application once created, and an
unchanged configuration does not create another archive. Existing backups
are not deleted. This is a partial configuration archive, **not** a complete
DucoBox image: paired devices, calibration curves and unrecognised settings
are not included. It cannot automatically restore configuration. No serial
number, IP address, MQTT credentials or raw serial response is archived.
Read the files locally using the regular service account or sudo; never post
unreviewed data on GitHub.

Use the test branch or offline installer only after validating the existing
boost and recovery. Restore AUTO, disable active control, then upgrade.
Confirm that the gateway publishes normal fresh measurements and, within a
few idle cycles, the Service parameters read sensor is 45, timestamps appear
and the archive exists. If not, leave the original settings intact and
inspect the service journal. No change to a maximum setting is authorised
by the inventory; actual airflow at the vents must be measured to commission
the ventilation system. Installer rollback preserves the old gateway;
archived files remain. More hardware tests (restart/MQTT loss and calibration)
are required before treating active features as reliable.


## Offline distribution

Download [the versioned installer](dist/DUCO-Gateway-v1.0.0.sh) on a connected
computer. Copy it to the Pi using your own SSH username/host. The script does
not need Internet access after Python dependencies have been installed.

Fresh installation:

```sh
bash DUCO-Gateway-v1.0.0.sh --install
```

Upgrade (first disable control using the **currently installed** version and
verify AUTO; resolve any pending transactions before upgrading):

```sh
bash DUCO-Gateway-v1.0.0.sh
cd ~/DUCO-Gateway-1.0.0
bash health.sh
```

The installer verifies its embedded archive checksum, refuses to overwrite an
existing extraction directory and defaults to upgrade. Use `--extract-only`
for inspection without installation or service changes. Built from an explicit
source allowlist with deterministic timestamps. Build locally using
`python3 build-bundle.py dist/DUCO-Gateway-v1.0.0.sh`.
Use the commit-pinned distribution URL to reproduce a specific release.

## Local commissioning and higher limits

Ordinary installation and MQTT operation never change persistent DUCO
parameters. Only the local, supervised commissioning CLI can change
`FanParaSet 1` (MAX HIGH LEVEL) and request `NodeSaveData 1`. The process
checks the supported board and physical identity, core status, AUTO/no
override and two matching inventories of 45 parameters, saves a private
transaction before writing, confirms readback, and does not replay a failed
write. It cannot certify airflow in cubic metres per hour.

Before commissioning, release any owned boost and disable control:

```sh
bash enable-control.sh --disable
bash commission.sh --inspect
```

If the box is currently at 80%, have the permitted installation limits and
actual airflow verified by a qualified technician before moving to 90%.
Maximum increase is 10 percentage points per transaction. Use
`bash commission.sh --set 90` only after that verification. The CLI asks for
`AIRFLOW VERIFIED` and `SET 90`. Reinspect and verify the resulting airflow
before the next stage. The final stage, `bash commission.sh --set 98`, also
requires completed 90% commissioning and the additional
`HIGH LIMIT VERIFIED` confirmation; 99% and 100% are not accepted.

If a write is uncertain, stop, leave it disabled and run
`bash commission.sh --inspect`. If and only if the journal reports TARGET
MATCH, `--finish` permits an explicitly confirmed save without replaying the
parameter write. Use `--restore` to restore the previous verified setting.
If save acknowledgement remains uncertain, `--accept` requires a locally recorded save intent and the operator
to confirm a real box power cycle **after an actual save attempt** and
matching parameter inventories; it sends no write. This is operator-confirmed
persistence evidence, not automatic proof of a power cycle. Never delete
the pending transaction to force an unlock.

Once commissioning is complete, inspect, return to AUTO, and choose the
local ceiling; none of these commands starts a boost:

- `bash enable-control.sh --enable`: ordinary cap of 80%.
- `bash enable-control.sh --enable-high`: separate opt-in up to 90%.
- `bash enable-control.sh --enable-high-98`: separate final-stage opt-in up to 98%.

The actual cap is the lesser of the selected software ceiling, MAX HIGH LEVEL
and MAX FAN OUT, verified twice. The Home Assistant slider is 20–cap in 1%
steps. Any boost above 60% is limited to 15 minutes. A supervised test at a
new percentage must measure actual response and return to AUTO first.
Percentages are controller settings, not measured airflow or RPM limits.

## Health, recovery and release status

```sh
bash health.sh
python3 -m unittest discover -s tests -q
```

The health script does not read credentials or change device state. It shows
installed code version, service state, recovery flags and relevant recent
gateway messages. Fresh telemetry and the exact device feedback must still
be confirmed in HA. Recovery is bound to the same physical board; a corrupt
or pre-1.0 ownership marker requires local reconciliation with the original
hardware, not deletion or writing to a new board. The upgrader refuses an
existing ownership marker before any code change.

**Field validation:** on the earlier v0.7.1 build the known box successfully
reached 80% override and target, with approximately 1921 rpm, and returned
to AUTO, override 255, target 10%, timer zero. 90% and 98% were not tested
on physical hardware at publication of 1.0.0. The software regression suite
does not establish measured airflow, fail-safe behavior on total power or
USB loss, compliance, or compatibility with other hardware. Active control
remains experimental and supervised; monitoring is the default.

See [CHANGELOG.md](CHANGELOG.md) for historical validation and
[SECURITY.md](SECURITY.md) for security and safety limitations.
