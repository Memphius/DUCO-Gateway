# DUCO Gateway (Raspberry Pi)

**v1.1.4 — humidity setpoint persistence observed on the supported board; CO2 commissioning remains experimental; SERVICE device inside Home Assistant MQTT, explicit configuration proposals and readback, supervised profiles, 15/30/45/60-minute boost, monitoring, diagnostics and reversible commissioning. Default boost maximum remains 80%; staged local opt-ins support up to 98%.** An independent Python bridge for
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
  For SERVICE proposals the gateway also needs subscription/read access to
  `duco/gateway/service/proposal/set/+`; HA needs publish permission there.
  These topics stage local proposals only and cannot directly write DUCO settings.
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

## Upgrade from 0.1.x–1.1.x

Copy the new repository to a separate directory on the Pi, then run:

```sh
bash upgrade.sh
```

The upgrade stops only the gateway, runs a preflight with the existing
configuration, backs up the old Python file, installs a systemd state-directory drop-in, and starts the new code. If a
validated measurement is not published within the bounded startup check,
the old code and prior drop-in are restored and restarted. MQTT settings, base systemd unit,
serial path and discovery identifiers stay intact. The original sensor unique IDs
and discovery topics are preserved; the firmware and service entities move to
the new SERVICE child device without deliberately deleting or recreating them.
Home Assistant's assigned entity IDs should remain unchanged. Review any
automation that targets the old device by device ID rather than entity ID.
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
  diagnostics. The only serial exception is recovery of a previously owned boost.
  SERVICE proposals are local files only, not hardware changes.
- Active mode adds only the verified node-1 override and release commands.
  No calibration, reset, installer or persistent DUCO settings are changed.
- The original ventilation and humidity control remain independent of HA
  outside an override. A higher observed humidity demand cancels a boost.

MQTT uses the configured local TCP listener, not TLS.
Use network segmentation and dedicated broker credentials. Do not forward
MQTT or SSH ports to the Internet.

### Entity reference: DucoBox Silent (parent device)

| Entity | Type | Meaning and effect |
|---|---|---|
| Luchtvochtigheid | Sensor, % | Relative humidity from the connected DUCO sensor; not necessarily whole-room humidity. |
| Luchttemperatuur | Sensor, °C | DUCO air-temperature reading. |
| Ventilatortoerental | Sensor, rpm | Actual instantaneous fan speed; not airflow. |
| Ventilatortoerental gefilterd | Sensor, rpm | Smoothed RPM from firmware. |
| Ventilatie doel | Sensor, % | Actual requested ventilation target from the BOX node; can differ from fan RPM. |
| Vochtvraag | Sensor, % | Firmware's humidity-related extraction demand. |
| Ventilatiestand | Sensor, text | Physical state reported by firmware, e.g. AUTO; different from the gateway's override selector. |
| Resterende looptijd | Sensor, s | Physical countdown, often zero during a gateway-owned boost because the native timer is unproven. |
| Firmware | Diagnostic sensor | Reported software version. |
| Board | Diagnostic sensor | Board model without a device serial number. |
| Core status | Diagnostic sensor | Reported health/error status. |
| Read commands | Diagnostic sensor | Allowlisted read commands whose responses are detected; not a remote console. |
| Serial retries | Diagnostic sensor | Count of serial measurement retries since process start. |
| Failed cycles | Diagnostic sensor | Count of unsuccessful measurement cycles since process start. |
| Boost ventilatiepercentage | Number, % | Selects the desired local boost level; does not start it. Zero means AUTO, never fan stop. |
| Boost duur | Select, min | 15/30/45/60 minutes, software timer; changing the selection alone does not start ventilation. |
| Ventilatiestand (override) | Select | AUTO releases a gateway-owned override; Laag/Midden/Hoog/Boost requests that local preset with selected duration. Physical demand has priority. |
| Stand Laag (lokaal) | Number, % | Saves local low preset, not the underlying native firmware setting. Changing it does not start a boost. |
| Stand Midden (lokaal) | Number, % | Local middle preset, same restrictions. |
| Stand Hoog (lokaal) | Number, % | Local high preset, capped by verified limit; no permanent firmware change. |
| Herstel lokale standaardstanden | Button | Clears local preset preferences; uses observed native values bounded to the current cap. Does not start ventilation or reset native firmware. |
| Start ventilatieboost | Button | Starts the chosen boost only if fresh preflight, demand, limit and ownership checks permit. |
| Herstel AUTO | Button | Releases the gateway-owned override; never clears an unrelated override. |
| Regelstatus | Sensor, text | Gateway state such as disabled/checking/idle/boost/recovery; does not itself control the fan. |
| Boost resterend | Sensor, s | Remaining gateway software timer, independent of physical countdown. |
| Override ruwe waarde | Sensor | 255 means no override; 0–100 is the observed physical override value. |
| Boost bovengrens | Sensor, % | Minimum of local opt-in cap, verified MAX HIGH LEVEL and MAX FAN OUT. Not airflow. |
| Laatste regelopdracht | Sensor, text | Actual result or refusal of the most recent control request. No write capability. |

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

Home Assistant discovery includes the boost percentage (0 to the verified
ceiling, in 1% steps), duration (15, 30, 45 or 60 minutes at all permitted
levels), Start ventilation boost and Restore AUTO. The 15-minute restriction
above 60% from 1.0.0 has been removed. This is still supervised experimental
control: longer high boosts have not been field-validated. Zero means AUTO
(no zero-airflow write). A positive command must exceed the actual automatic
target and humidity demand; there is no forced reduction below demand.
Defaults are 40% and 15 minutes; settings alone never change fan speed. The
chosen range does not certify airflow or safety for every installation. Commands are accepted only from a live MQTT
session, are not retained, and must be fresh. MQTT v3.1.1 cannot distinguish
a live publisher using RETAIN from a live non-retained publication; restrict
command-topic access and do not publish retained commands. Reconnected retained
deliveries are discarded. Retriggering the same preset or changing settings
during an owned boost is rejected; an explicitly different preset first
releases only the owned override, then runs a fresh start preflight. There is
no automatic restart of an interrupted boost. The last-command sensor explains
refusal, confirmed starts and recovery without changing the existing control
status enumeration.

Additional sensors report control status, software boost seconds remaining,
raw box override (255 means no override), the verified ceiling, the last
command result and read-only native profile parameters. The original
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

## Preset selector and firmware stand research

Select AUTO, Laag, Midden, Hoog or Boost on **Ventilatiestand (override)**.
Use the same selected boost duration for each profile. The three local percent
sliders can individually be set from 0 to the currently verified ceiling.
They persist locally in a private state file; no operation runs automatically
after reboot. Reset the local sliders to the real firmware default values
with **Herstel lokale standaardstanden** (does not write DUCO configuration).

This exact Silent firmware has indexed settings AutoMin, AutoMax, Manual 1,
Manual 2, Manual 3 and Manual Timeout in `NodeConfigGet 1`. The bridge
validates their indices, labels, units and values, reads them during an idle
cycle with two matching reads, and requires two matching fresh reads plus the existing safety
preflight before launching a named stand. If the read fails, it does not guess
a default. Defaults are the observed firmware percentages, clipped only to
the verified ceiling; locally saved settings above a newly reduced cap are
refused until corrected. Zero or a percentage at/below demand preserves AUTO.
No physical firmware parameter is changed by a local slider.
The firmware timeout sensor is informational: the selected boost duration
is a gateway monotonic timer.

The six parameters were read directly over SSH on the supported board on
29 December 2026: AutoMin 10%, AutoMax 100%, Manual 1 15%, Manual 2 50%,
Manual 3 100% and Manual Timeout 15 min. These are the observed configuration
values, not universal factory defaults or proof of allowed airflow.

In 1.1.1, the **Firmware standen uitleesstatus** and **Firmware standen laatst
bevestigd** sensors distinguish fresh, stale and not-yet-read values.
After a UART reopen, the profile read is due immediately, on the next
eligible idle cycle, independent of the optional service inventory. Failed
reads retry after 30 seconds; ordinary refresh is every 15 minutes.
The last matching read remains visible in memory as stale until refreshed
or a different board is identified. An actual service restart requires a new
read. These cached values are for display only: they never authorize a
ventilation write, and the original fresh start checks remain mandatory.
When the main measurement link is offline, HA availability remains offline.

**Not native MAN/CNT mode:** the actual serial `Network` mode can remain AUTO
while a percentage override is active. The source protocol and exact-model
command list do not establish an operational MAN/CNT command over USB. No
unverified `NodeConfigSet`, `NodeParaSet` or guessed state setter is used to
activate these profiles. In native AUTO the physical humidity control
continues; an external manual state or rising demand is not overridden.
The known serial override has no proven hardware-native expiry. The selector
state is based on readback of an owned override, not optimistic UI changes.

Research references:
- [Exact firmware fixture and protocol](https://github.com/arnemauer/ventilation-web-tool/blob/main/js/fixtures-logs.js)
- [Serial protocol](https://github.com/arnemauer/ventilation-web-tool/blob/main/PROTOCOL.md)
- [RF and serial gateway distinction](https://github.com/arnemauer/Ducobox-ESPEasy-Plugin)

## SERVICE — configuration inside the MQTT integration

Open **Settings → Devices & services → MQTT → DucoBox Silent SERVICE**.
This is a child device of DucoBox Silent in Home Assistant's device registry
(using MQTT single-component discovery with `device.child_device`); not a Lovelace
dashboard, a second broker, or a separately installed custom integration.
Use a Home Assistant version that supports MQTT child devices.
The **Configuration** section contains proposal controls. Firmware readback
and service history/status are in **Diagnostics**. The parent device retains
live sensors and operational controls. Existing service/profile sensor unique
IDs and discovery topics are stable. No separate YAML/dashboard installation.

### Entity reference: service configuration

The two editable numbers are **proposals**, not actual firmware values. The
read-only diagnostic sensors are the source of truth. This first supervised
release intentionally requires a local confirmation for a permanent write.
All ranges below are gateway commissioning policy, not manufacturer certified
limits. Never change parameters to bypass demand, building ventilation
requirements or measured airflow limits.

| Entity in SERVICE | Type / units | Effect and limits |
|---|---|---|
| Vochtsetpoint voorstel | Configuration number, % | Stages a humidity target, 50–80% in 1% steps, at most 10 percentage points from the current setting. Lowering may make the box request more extraction sooner/longer; raising may allow higher humidity. The duct reading is not necessarily the bathroom room RH. No firmware change until locally confirmed. |
| CO2 setpoint voorstel | Configuration number, ppm | Stages a CO2 target, 600–1000 ppm, 50 ppm steps, at most 200 ppm per transaction. Lowering may increase ventilation when a compatible CO2 sensor is present; raising may permit higher CO2. A value does not prove a CO2 sensor exists. |
| Wis SERVICE voorstel | Configuration button | Discards only the unapplied draft. Does not restore a saved firmware change. |
| SERVICE wijzigingsstatus | Diagnostic sensor | Shows no draft, waiting for local confirmation, invalid/expired proposal, or recovery required. A proposal is not an acknowledgement or successful save. |

Only one proposal may be pending at a time; a new value for that same field
replaces it, while a different field requires completing or clearing the old
draft. A proposal expires after 30 minutes. Requests are accepted only with
fresh, matching service inventory and no owned boost or pending commissioning.
The broker subscription uses the same bounded session-scoped, non-retained
command mechanism. In read-only mode proposals still work. No MQTT message
can call the firmware write routine. Do not retain or automate commissioning
requests. The actual firmware value stays unchanged until proven by readback.

### Entity reference: actual service values

All the following are **read-only** firmware configuration or verification
sensors. They are not controls.

| Entity in SERVICE | Units / interpretation | What changing the underlying firmware setting may affect |
|---|---|---|
| Service vochtsetpoint | % RH; `SensorCtrlParaGet 0` | The humidity regulation threshold/reference. Lower values can increase extraction and heat loss; higher values can permit more moisture. Proposal supported. |
| Service vochthysterese | percentage points RH; index 1 | The separation between switching thresholds; may influence cycling and response. Exact control algorithm is firmware-dependent. Not writable in this release. |
| Service vochtstijgingsdetectie | 0/1; index 2 | Enables/disables humidity-rise logic if supported. Exact behaviour depends on other delta parameters. Not writable. |
| Service CO2 setpoint | ppm; index 14 | CO2 demand reference if a compatible sensor is fitted. Proposal supported; do not assume there is a sensor. |
| Service CO2 hysterese | ppm; index 31 | May change the CO2 control deadband and cycling. Not writable. |
| Service automatische kalibratie | 0/1 | Reports the enabled flag, not whether calibration is currently running. Calibration can change airflow calibration; the gateway cannot start calibration. |
| Service maximumstand | % | `FanParaGet` MAX HIGH LEVEL, a configured fan/high-level limit used to bound gateway boosts. Separate from native Manual 3 and AutoMax, not a measured airflow or guarantee of automatic-demand cap. Local fan commissioning only. |
| Service maximale ventilatoruitgang | % | MAX FAN OUT, an output limit also used in boost ceiling checks. Not actual RPM or airflow. Not writable. |
| Service minimumtoerental instelling | rpm | Configured minimum fan speed. The real live RPM is a separate sensor. Not writable. |
| Service parameters gelezen | count | 45 recognised parameters across the three groups when a complete inventory is confirmed. No editable setting. |
| Service uitlezing UTC | timestamp | Time of last complete read, not time of MQTT republication. HA may display local time. No editable setting. |
| Service back-up UTC | timestamp | Time of the last matching immutable archive; can be older than the most recent read when values did not change. |
| Service uitleesstatus | text | Waiting, reading, current, stale or failed. Old values are informational only; never authorise writes. |
| Service ouderdom uitlezing | seconds | Age of last complete inventory, increasing even when values are unchanged. |

### Entity reference: native profiles

| Entity in SERVICE | Units | Meaning / effect |
|---|---|---|
| Firmware AUTO minimum | % | `AutoMin`, native automatic range lower setting. Not the local boost setting. |
| Firmware AUTO maximum | % | `AutoMax`, native automatic upper setting. Distinct from MAX HIGH LEVEL and MAX FAN OUT. |
| Firmware laagstand | % | `Manual 1` configured physical profile; used as the default for local Laag after verification. |
| Firmware middenstand | % | `Manual 2` configured physical profile; used as the default for local Midden. |
| Firmware hoogstand | % | `Manual 3` configured physical profile; used as the default for local Hoog, clipped to verified boost limit. |
| Firmware handmatige looptijd | min | Native Manual Timeout. Not the local boost timer. |
| Firmware standen uitleesstatus | text | Whether two matching native profile reads are current, stale or unavailable. |
| Firmware standen laatst bevestigd | timestamp | Time of the last matching profile read. |

These native profile settings are read-only pending exact-model write and
recovery validation. The operational Laag/Midden/Hoog sliders change only
local gateway presets; they do not overwrite these six firmware settings.

### How to validate and apply a first setpoint

1. Wait for 45 parameters, current service status and the correct **actual**
   humidity/CO2 values. The SERVICE configuration numbers represent drafts.
2. Enter one proposed value (for example 65% from 70% RH). Check the
   modification-status sensor. Do not expect actual humidity regulation to
   change yet.
3. At the physical box, supervised, with AUTO and no override, disable
   gateway boost control and apply the proposed value locally within 30 min:

   ```sh
   cd ~/DUCO-Gateway-1.1.4
   bash enable-control.sh --disable
   bash commission.sh --apply-proposal
   ```

   The terminal shows the actual raw before/after values and asks for a typed
   confirmation such as `SET HUMIDITY 65` or `SET CO2 750`. RH is transmitted
   in hundredths of percent (6500 = 65%); CO2 uses ppm. It verifies the
   physical identity, all 45 settings twice, AUTO/no override/core status and
   the exact draft baseline. It saves a private transaction before sending
   one allowlisted parameter write (`SensorCtrlParaSet 0` or `14`), verifies
   all 45 settings twice, then requests one **experimental `DataSave`** and
   verifies again. The operator must additionally type `DATASAVE ALL` before
   any new parameter write. Unlike a node-specific save, DataSave can commit
   other unsaved board data. Only proceed when no other settings are awaiting
   save. All eight DATAMNGR module descriptors must match the observed
   BMB-BASIC 2V3 / 14033.5.4.0 layout (including SNSR CTRL) and report OK
   before writing, immediately before saving and after a confirmed reply.
   This checks descriptors and 45 observed settings, not all firmware bytes.
   On 29 December 2026, the 70% → 65% humidity change persisted after an
   operator-confirmed physical power interruption on the supported board,
   despite an uncertain DataSave acknowledgement. CO2 storage and its
   actual control effect remain untested; do not assume the same result.
   Any unexpected value or uncertain reply stops the procedure. Neither a
   parameter write nor a save with recorded intent is automatically retried.
   No automatic hardware write happens from HA.
4. After the local command restarts monitoring, run `--inspect`. If TARGET
   MATCH and a save was attempted, carry out an actual DUCO power cycle using
   the normal safe power-disconnection method (not a Pi restart). Run
   `--inspect` again. If TARGET MATCH, run `--accept` and confirm the actual
   power interruption. If BASELINE MATCH, run `--accept-baseline` and confirm
   the actual power interruption. Both are read-only and archive the journal.
   If MISMATCH, stop; do not unlock or send another save. A successful
   DataSave reply and matching RAM readback alone leave the journal pending.
   The boot counter may not change, so the power interruption is operator-
   confirmed, not automatically proven. Check fresh HA telemetry and compare
   humidity peaks and time to return to baseline over comparable showers.
   A lower setpoint alone does not establish improved room humidity.

If a parameter-write reply is uncertain, keep boost disabled and inspect.
Only if the desired target matches and **no save intent exists** can
`--finish` send a single explicitly confirmed DataSave without replaying the
parameter write. Never repeat a save with recorded intent. After a confirmed
target has persisted, `--restore` can start a distinct supervised transaction
to restore the previous setting; repeat the power-cycle verification. If the
restore fails and the previously requested target persists after a real
power interruption, `--accept` archives the failed restore as such. If only
the original baseline matches after the interruption, `--accept-baseline`
sends no write. Do not remove pending files manually. Read-only monitoring
restarts on exit. Keep boost disabled until recovery is complete. Enabling
boost is a separate local action.

### Service inventory and private backup

For the supported Silent board/firmware, after diagnostic checks, the gateway
reads FanParaGet, SensorCtrlParaGet and VentCtrlParaGet, one group per regular
eligible measurement. It skips groups during owned boost, manual mode,
pending commands or serial fault. A new complete capture is attempted at most
every 15 minutes on success; failed reads back off for two minutes. The
most recently verified inventory remains visible in memory, marked stale or
failed and with its original timestamp/age after a fault. A different known
board identity clears the display. A service restart still requires new
readback; previous archive values are never presented as a fresh capture.
Actual connection loss still makes the entities unavailable.

Complete captures archive 45 recognised settings under
`/var/lib/duco-gateway/service-inventory/inventory-*.json`. Files are private
and immutable by the application; unchanged settings reuse the most recent
archive. The unapplied proposal is in `service-proposal.json`; write
transactions are in `commissioning/`. These are partial configuration
records, not a complete firmware/paired-device/calibration backup. The
private transaction includes a local board hash and full before/after
inventory. Do not post unreviewed archives or logs to GitHub.

## Offline distribution

Download [the versioned installer](dist/DUCO-Gateway-v1.1.4.sh) on a connected
computer. Copy it to the Pi using your own SSH username/host. The script does
not need Internet access after Python dependencies have been installed.

Fresh installation:

```sh
bash DUCO-Gateway-v1.1.4.sh --install
```

Upgrade (first disable control using the **currently installed** version and
verify AUTO; resolve any pending transactions before upgrading):

```sh
bash DUCO-Gateway-v1.1.4.sh
cd ~/DUCO-Gateway-1.1.4
bash health.sh
```

The installer verifies its embedded archive checksum, refuses to overwrite an
existing extraction directory and defaults to upgrade. Use `--extract-only`
for inspection without installation or service changes. Built from an explicit
source allowlist with deterministic timestamps. Build locally using
`python3 build-bundle.py dist/DUCO-Gateway-v1.1.4.sh`.
Use the commit-pinned distribution URL to reproduce a specific release.

## Local commissioning and higher limits

Ordinary installation and MQTT operation never change persistent DUCO
parameters. Only the local, supervised commissioning CLI can change
 `FanParaSet 1` (MAX HIGH LEVEL), the two strictly staged setpoints above,
and request their respective saves. The fan path remains `NodeSaveData 1`;
the setpoint path uses the experimental local-only `DataSave`. The process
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

For fan commissioning, if a write is uncertain, stop, leave it disabled and run
`bash commission.sh --inspect`. If and only if the journal reports TARGET
MATCH, `--finish` permits an explicitly confirmed fan save without replaying the
parameter write. For sensor commissioning follow the stricter DataSave rules
above (no replay of a recorded save intent). Use `--restore` to restore the previous verified setting.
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
and MAX FAN OUT, verified twice. The Home Assistant slider is 0–cap in 1%
steps (0 means AUTO, positive values must exceed demand). Durations 15, 30,
45 and 60 minutes are available at all verified levels. A supervised test at
a new percentage must measure actual response and return to AUTO first.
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
on physical hardware at publication of 1.0.0. The 1.1.0 direct SSH profile
readback was confirmed on 29 December 2026. The 1.1.1 installation and automatic service/profile readback were confirmed
in HA on the supported device. The 1.1.4 humidity proposal and local
commissioning were exercised on 29 December 2026: 70% → 65% RH was read
back twice, DataSave was sent once (acknowledgement timed out), and 65%
was again read back after an operator-confirmed physical power interruption.
All 45 monitored parameters matched the expected configuration and all
eight module descriptors reported OK. The transaction was archived; the
service resumed monitoring with no pending transaction or owned boost.
The unchanged boot counter is not independent proof of a power cycle.
CO2 remained at 800 ppm and no CO2 write or functional test was performed.
Full HA child-device migration and all entity availability paths have not
been independently validated.
Extended duration and recovery paths still require field validation; long high boosts and native mode activation are
not established by the automated tests. The software regression suite
does not establish measured airflow, fail-safe behavior on total power or
USB loss, compliance, or compatibility with other hardware. Active control
remains experimental and supervised; monitoring is the default.

See [CHANGELOG.md](CHANGELOG.md) for historical validation and
[SECURITY.md](SECURITY.md) for security and safety limitations.
