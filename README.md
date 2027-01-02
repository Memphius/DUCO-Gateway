# DUCO Gateway (Raspberry Pi)

**v1.1.6 + read-spread hotfix — stability candidate. Optional serial batches are deferred after a failed read or reconnection. Installation and initial HA telemetry have been verified; long-term serial stability remains under observation. Existing control and persistence safeguards remain. Default boost maximum is 80%; staged local opt-ins support up to 98%.** An independent Python bridge for
a DucoBox Silent and Home Assistant via local MQTT. This is not an official DUCO
product. No Internet or cloud service is needed during operation.

## Optional serial follow-up (2 January 2027)

Later field operation still produced incomplete serial replies after the
read-spread change. The original source of `LOG DATA LOST` remains unresolved.
The following exact-source modules build a separate opt-in sequence:

1. [Passive diagnostics v2](patches/read-diag-v2-20270101) observes existing
   calls within a bounded 24-hour window and provides a read-only report.
2. [Early read-loss rejection](patches/read-repair-20270101) rejects a received
   lost-output marker immediately instead of waiting for the missing prompt.
   It keeps incomplete replies rejected and leaves write acknowledgements intact.
3. [Verified-idle read interval](patches/low-rate-20270102) changes the pause
   after a successful verified-idle measurement from 25 to 60 seconds. Other
   control-state cadences and the normal failed-cycle schedule remain unchanged.

The source builders and standalone installers reproduce the installed follow-up
hashes. The last module was installed and a roughly 62-second natural
measurement cadence was observed. This is short initial evidence; complete
background refresh and long-term stability remain to be established. A slower
humidity update may delay a Home Assistant shower trigger by roughly 35 seconds.
See the [follow-up status and limitations](docs/serial-follow-up-status.md).
The root gateway and regular distribution remain the read-spread baseline
described below. These modules do not add a console SET or firmware update.

## Current stability candidate (1 January 2027)

The repository now includes the exact gateway source used for the installed
`duco-read-spread-20270101-1` hotfix: SHA256
`65dcd019fd80d939c7f1a45549c2d110847303a182857a3fb3b22a49615653dd`.
The gateway version stays **1.1.6** so existing local enable/health checks remain
compatible. The startup journal also prints `DUCO_READ_SCHEDULE` with the patch
ID; use the source hash/patch ID to distinguish it from the earlier 1.1.6
candidate. The previous tagged releases and distributions remain historical.
This update is a candidate on main, not a claim that UART errors are solved.

After a serial session/retry change or failed cycle, optional reads require
at least **60 seconds** of quiet and **two successful normal measurements** on
the same connection. Thereafter at most one optional batch can follow a newly
completed normal measurement, with at least 10 seconds between batch starts.
Core diagnostics, native profiles and SERVICE inventory are spread over
measurement rounds. A partial valid SERVICE inventory finishes before other
optional work. Profile/core batches still contain up to five/three reads;
mandatory four-read safety inspection is not delayed by this scheduler.

The four normal measurements, 25-second delay after a normal measurement,
5-second owned-boost cadence, 1-second stop follow-up, parser, 8-second timeout,
retry logic, Start/Stop/recovery and write authorisation checks are unchanged
by the read-spread hotfix. Optional values can temporarily be unknown/stale;
they never provide fresh authority for a write. Pending commands and owned
boosts take priority. Core diagnostics remain possible in monitor-only and
external modes; profile/SERVICE reads require idle AUTO without override.

The bounded passive diagnostic hook is also retained. It is **off by default**
without the matching root-owned, short-lived activation file. No diagnostic
window is created or renewed by a normal installation, upgrade or by the
read-spread installer. It observes existing calls only, with at most 24 timeout
and 48 availability details per process, plus one startup event, and a maximum
two-hour deadline. It does not accept a missing prompt or change device settings.

**Initial field evidence:** on 1 January 2027 the installed hotfix delivered
20 successful natural measurement cycles with all three error counters zero,
AUTO, no owned boost and `no_error`; a complete 45-parameter SERVICE inventory
was received in HA. Counters start again with each gateway process. This short
window does not establish a lower long-term error rate, absence of every
restart, or a full resolution of `LOG DATA LOST`.

The exact-source maintenance installer and 35 offline installer tests are in
[patches/read-spread-20270101](patches/read-spread-20270101). It is only for the
previously diagnosed 1.1.6 source and refuses other hashes; ordinary users should
use the full candidate distribution below. If the hotfix is already installed,
no further upgrade or ventilation action is needed to synchronise GitHub.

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
  For SERVICE adjustment the gateway also needs subscription/read access to
  `duco/gateway/service/proposal/set/+`; HA needs publish permission there.
  These topics can change the two allowlisted settings when local control opt-in is enabled. Restrict publish permissions to trusted HA administrators.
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
manual-mode countdown. The gateway publishes fresh readings about every 30 seconds (about 5–10 seconds during an active boost). Eight additional diagnostic entities show firmware, board type, core status,
observed read commands, serial retries, failed cycles, successful cycles and
SERVICE inventory failures (counters since process start). Essential firmware
diagnostics are refreshed every 15 minutes on success, become due after a
serial connection change and are retried after two minutes if incomplete.
The optional scheduler described above determines the next eligible read slot. The
long optional `Help /all` query is no longer sent during periodic monitoring;
read-command reporting is based on successful measurements and diagnostics
from the current serial connection. No hardware identifiers are published.

- MQTT discovery configuration and availability are retained; measurements and commands are not.
- MQTT reconnect and USB read failure handling are automatic. The serial
  connection stays open and one failed cycle is retried with a reopened UART.
  Only after both attempts fail is telemetry marked offline. No stale reading
  is republished as a new measurement. Allowlisted reads are paced at 8 ms per
  byte instead of 4 ms and accept an indented terminal prompt; an exact echo,
  terminal prompt, bounded frame and strict parsing remain mandatory. Hardware
  write and save acknowledgement paths are unchanged. This may reduce dropped
  responses on the older DUCO firmware; field measurements must establish the
  effect.
- No hardware serial numbers or raw diagnostic logs are published.
- In read-only mode the bridge sends the allowlisted measurements and read-only
  diagnostics. The only serial exception is recovery of a previously owned boost.
  No new SERVICE write is accepted while control is disabled.
- Active mode adds verified node-1 override/release and the two allowlisted
  live setpoint commands. Separate explicit confirmation is required for
  global persistence. No calibration, arbitrary commands or reset are exposed.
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
| Successful cycles | Diagnostic sensor | Completed valid measurement cycles since process start (including cycles recovered by a retry). |
| Service read failures | Diagnostic sensor | Number of incomplete periodic SERVICE inventory attempts, separate from the measurement retry counter. |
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
The **Configuration** section contains live setpoint controls and separate storage actions. Firmware readback
and service history/status are in **Diagnostics**. The parent device retains
live sensors and operational controls. Existing service/profile sensor unique
IDs and discovery topics are stable. No separate YAML/dashboard installation.

### Entity reference: service configuration

The two configuration numbers now set the **actual live firmware setting**,
after checking the hardware and reading all 45 parameters twice. A confirmed
value is shown only after readback. The original MQTT unique IDs and topics
are preserved (including the old internal word `proposal`). No SSH
confirmation is required for daily use after one-time local control opt-in.
All ranges are gateway policy, not manufacturer-certified limits.

| Entity in SERVICE | Type / units | Effect and limits |
|---|---|---|
| Vochtsetpoint (live) | Configuration number, % RH | 50–80% in 1% steps, at most 10 percentage points per change. Lowering may increase extraction and heat loss; raising may permit more moisture. Duct RH is not necessarily bathroom RH. |
| CO2 setpoint (experimenteel, live) | Configuration number, ppm | 600–1000 ppm, 50 ppm steps, at most 200 ppm per change. Requires a compatible CO2 sensor for a functional effect. Not hardware-tested. |
| Annuleer SERVICE aanvraag | Button | Cancels a queued request or old draft; does not reverse a setting already written. |
| Bereid globale DUCO-opslag voor | Button | Arms storage for 120 seconds for the current confirmed settings, in the same MQTT session. |
| Bevestig globale opslag (alle DUCO-data) | Button | Explicitly authorises one global DataSave after fresh checks. Can also commit other unsaved board settings. Never automate. |
| Bevestig uitgevoerde DUCO-spanningscyclus | Button | After physically power-cycling the DUCO box, compares the full observed settings against the expected or original baseline. The operator, not the gateway, confirms the power interruption. |
| SERVICE wijzigingsstatus | Diagnostic sensor | Pending read, confirmed live value, storage verification, expired request or recovery required. |

The box must be in AUTO with no override, no countdown, no pending local
commissioning and no owned boost. A stale service inventory does not authorise
a write: fresh hardware checks are made for each new request; failed reads
retry for up to 180 seconds without repeating a parameter write. Requests
expire or are cancelled on disconnect. The setting is verified in RAM before
reporting success; **a normal edit never calls DataSave**. An earlier draft
from an older release is not applied automatically.

### Entity reference: actual service values

All the following are **read-only** firmware configuration or verification
sensors. They are not controls.

| Entity in SERVICE | Units / interpretation | What changing the underlying firmware setting may affect |
|---|---|---|
| Service vochtsetpoint | % RH; `SensorCtrlParaGet 0` | The humidity regulation threshold/reference. Lower values can increase extraction and heat loss; higher values can permit more moisture. Live adjustment supported. |
| Service vochthysterese | percentage points RH; index 1 | The separation between switching thresholds; may influence cycling and response. Exact control algorithm is firmware-dependent. Not writable in this release. |
| Service vochtstijgingsdetectie | 0/1; index 2 | Enables/disables humidity-rise logic if supported. Exact behaviour depends on other delta parameters. Not writable. |
| Service CO2 setpoint | ppm; index 14 | CO2 demand reference if a compatible sensor is fitted. Experimental live adjustment supported; do not assume there is a sensor. |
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

1. After installing 1.1.6 and enabling normal control once, open the SERVICE
   child device. Verify actual humidity and CO2 values are displayed.
2. Enter one new humidity value (for example 65% from 70% RH). Wait for the
   SERVICE status to confirm actual DUCO readback. It sends a single
   `SensorCtrlParaSet 0 6500` only after a healthy board/core check and two
   matching reads of all 45 monitored parameters. CO2 uses index 14 and ppm.
3. No terminal confirmation or persistent save is needed for the live change.
   A timeout or uncertain acknowledgement triggers read-only comparison
   against the private journal, never a repeated write. An unexpected
   configuration blocks further changes. To reverse a confirmed unsaved
   change, explicitly set the old value again.
4. Only if persistence is needed, and no unrelated board settings are
   awaiting save, press **Bereid globale DUCO-opslag voor**, then **Bevestig
   globale opslag (alle DUCO-data)** within 120 seconds. The gateway rechecks
   45 monitored settings, identity, AUTO/no override/core status and the
   eight expected healthy DATAMNGR module descriptors, then attempts DataSave
   once. This can save data outside the observed 45 parameters; it is not a
   full backup. Acknowledgement alone is not proof of persistence.
5. After the save attempt, carry out an actual DUCO power interruption using
   the normal safe power-disconnection method (not a Pi restart). Press
   **Bevestig uitgevoerde DUCO-spanningscyclus** only after that interruption.
   Matching original values indicate the save did not persist; matching target
   values support persistence. Other values stop further control pending
   investigation. No additional write is sent. No automatic power cycle
   or independent power-cycle detection is provided.

The 1.1.4 local humidity save was field-tested. On 29 December 2026 the
1.1.5 HA workflow also verified a 65% → 70% RH change and retained 70%
after an operator-confirmed physical DUCO power interruption, with the
service reporting permanent confirmation. The box returned to AUTO with
no override and no core error. CO2 storage and its actual control effect
remain untested. Compare comparable showers to establish any reduction in humidity.
Legacy local commissioning remains available with a matching installed build,
but is blocked while a live transaction is open. Do not remove pending files
manually or send retained service or actuator commands.

### Comparing serial stability

After upgrading, leave the gateway in AUTO without initiating a boost or
changing a SERVICE setpoint. For a comparable window (at least two hours,
ideally overnight), record the increase of **Serial retries**, **Successful
cycles**, **Failed cycles** and **Service read failures**. Retry fraction is
`delta retries / (delta successful cycles + delta failed cycles)` for a single
process lifetime; the counters reset when the gateway restarts. Home Assistant
can record reset-aware statistics for all four counters. Confirm the SERVICE
inventory returns to Actueel after any incomplete read and that fresh humidity
and RPM measurements continue. A transient failure must never authorize a
write; all active boost and SERVICE write preflights remain unchanged in policy.
Do not treat the number of offline tests as proof of hardware reliability.

### Service inventory and private backup

For the supported Silent board/firmware, after diagnostic checks, the gateway
reads FanParaGet, SensorCtrlParaGet and VentCtrlParaGet, one group per regular
eligible measurement. It skips groups during owned boost, manual mode,
pending commands or serial fault. A new complete capture is attempted at most
every 15 minutes on success; failed reads back off for 30, 60 and then at most 120 seconds. Optional profile and core-diagnostic reads are deferred while a partial SERVICE inventory is in progress. A new serial connection discards partial groups; previous complete values remain display-only until reverified. The
most recently verified inventory remains visible in memory, marked stale or
failed and with its original timestamp/age after a fault. A different known
board identity clears the display. A service restart still requires new
readback; previous archive values are never presented as a fresh capture.
Actual connection loss still makes the entities unavailable.

Complete captures archive 45 recognised settings under
`/var/lib/duco-gateway/service-inventory/inventory-*.json`. Files are private
and immutable by the application; unchanged settings reuse the most recent
archive. Legacy unapplied proposals can remain in `service-proposal.json`;
local transactions are in `commissioning/` and live transactions in
`live-setpoints.json`. These are partial configuration
records, not a complete firmware/paired-device/calibration backup. The
private transaction includes a local board hash and full before/after
inventory. Do not post unreviewed archives or logs to GitHub.

## Offline distribution

Download [the candidate installer](dist/DUCO-Gateway-v1.1.6-read-spread.sh) on a connected
computer. Transfer it to the Pi through your usual trusted file transfer or local media. Run it locally; no SSH session is required if a local console is available. The script does
not need Internet access after Python dependencies have been installed.

Fresh installation:

```sh
bash DUCO-Gateway-v1.1.6-read-spread.sh --install
```

Upgrade (first disable control using the **currently installed** version and
verify AUTO; resolve any pending transactions before upgrading):

```sh
bash DUCO-Gateway-v1.1.6-read-spread.sh --upgrade-with-controls
```

The optional `--upgrade-with-controls` performs the one-time supervised opt-in
with an explicit ENABLE prompt after a successful upgrade. No boost starts
automatically. Without this option, controls remain visible but unavailable
until enabled. The installer verifies its embedded archive checksum, refuses to overwrite an
existing extraction directory and defaults to upgrade. Use `--extract-only`
for inspection without installation or service changes. Built from an explicit
source allowlist with deterministic timestamps. Build locally using
`python3 build-bundle.py dist/DUCO-Gateway-v1.1.6-read-spread.sh`.
Use a commit-pinned distribution URL to reproduce this specific candidate.
The extraction directory remains `DUCO-Gateway-1.1.6`; an existing directory is
refused rather than overwritten. Retain the old directory/backup for rollback.

## Local commissioning and higher limits

Ordinary installation does not write DUCO parameters. Only the local,
supervised commissioning CLI can change `FanParaSet 1` (MAX HIGH LEVEL).
The two live setpoints and separately authorised global save are available
in HA; legacy local setpoint commissioning remains separate. The fan path
remains `NodeSaveData 1`; sensor persistence uses experimental `DataSave`.
The local process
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
In 1.1.5, the HA operational controls were rediscovered and active control
was successfully enabled. A live humidity change (65% → 70%) was read back
at 70%; a separate global-save attempt and operator-confirmed physical
power interruption were followed by permanent confirmation in HA. AUTO,
override 255, idle regulation and no core error were observed after recovery.
The periodic SERVICE inventory can be marked stale after a serial session
change; this is not authority for another write. The live write path has
its own fresh double-read checks. No new 1.1.5 boost-duration or CO2
functional test was performed in this confirmation. The local regression
suite passed 185 tests. These results do not prove an independent power
cycle or a measured ventilation performance improvement.
Full HA child-device migration and all entity availability paths have not
been independently validated.
Extended duration and recovery paths still require field validation; long high boosts and native mode activation are
not established by the automated tests. The software regression suite
does not establish measured airflow, fail-safe behavior on total power or
USB loss, compliance, or compatibility with other hardware. Active control
remains experimental and supervised; monitoring is the default.

See [CHANGELOG.md](CHANGELOG.md) for historical validation and
[SECURITY.md](SECURITY.md) for security and safety limitations.
