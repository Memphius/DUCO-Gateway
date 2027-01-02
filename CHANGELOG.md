# Release history

## 1.1.6 optional read-loss and lower-rate follow-up (2 January 2027)

- Add portable, exact-source builders and standalone maintenance installers for
  early read-loss rejection and the subsequent verified-idle interval change.
  The root gateway and regular distribution retain the read-spread baseline.
- Reject `LOG DATA LOST` / `LOGDATA LOST` in read-only responses as soon as the
  marker arrives. Do not accept the partial data, relax framing, change write
  acknowledgement handling or extend the existing eight-second timeout.
- Change only the successful verified-idle measurement pause from 25 to 60
  seconds. Preserve owned/release/failure cadences, control heartbeat, command
  preflight, cache age limits, expiry and recovery rules. Add a startup marker
  to distinguish the low-rate source while VERSION remains 1.1.6.
- Add synthetic serial, stateful scheduler and installer tests, plus CI for the
  reproducible follow-up chain. Private household frames and reports are not
  part of the public test material.
- Field status: the low-rate source was installed with a new valid measurement;
  a roughly 62-second natural interval was observed. Later data loss after the
  separate one-shot console experiment shows that its acknowledgement did not
  establish a verified mask or lasting repair. Complete background refresh,
  representative error rate and shower response remain open.

## 1.1.6 optional passive diagnostics v2 (1 January 2027)

- Add reproducible, opt-in 24-hour read failure diagnostics with bounded raw fragments, prior-read metadata, operation/phase attribution and numeric profile comparison. Preserve the exact root read-spread gateway and normal distribution.
- Add an exact-source maintenance installer/rollback and a current-invocation read-only report with bounded journal, clock and kernel evidence. No new UART/MQTT polls, parser relaxation, timeout change or firmware setter.
- 360 offline private-delivery tests pass. Subsequent field retries and incomplete SERVICE/profile reads remain unresolved; the earlier short zero-counter observation was not durable acceptance. This update captures evidence rather than claiming a permanent serial fix.

## 1.1.6 + read-spread hotfix — candidate (1 January 2027)

- Synchronise the repository with the installed 1.1.6 stability candidate and
  `duco-read-spread-20270101-1`; retain VERSION 1.1.6 and its existing helper
  compatibility. Source identity is the startup patch marker and SHA256
  `65dcd019fd80d939c7f1a45549c2d110847303a182857a3fb3b22a49615653dd`.
- After reconnect/retry or failed cycle, require 60 seconds and two successful
  normal measurements before optional serial work. Permit only one optional
  batch per new normal measurement, with a 10-second minimum batch-start gap.
  Prioritise a valid partial SERVICE snapshot, commands, owned boost and pending
  SERVICE requests; preserve the two-minute incomplete-diagnostics backoff.
- Preserve monitor-only/external-mode core diagnostics, normal/owned/stop-tail
  measurement cadences, serial parsing/timeouts, safety inspection, control,
  live-setting and recovery code. Profile/core batches remain five/three reads;
  the scheduler reduces optional bursts, not all serial traffic.
- Include the existing opt-in, time-/volume-bounded passive read diagnostic
  hook, disabled by default. Normal installs and this scheduling patch do not
  create or extend its activation file. Lost/incomplete replies stay rejected.
- Add portable main-loop, diagnostics and installer tests, exact-source patch
  material and a freshly built candidate distribution. The full offline suite
  covers 287 tests (198 existing, 29 diagnostics, 25 scheduling, 35 installer).
- Initial field observation: 20 successful measurement cycles and zero serial
  retries, failed cycles or SERVICE read failures, AUTO/no override/no core
  error, and completion of the 45-parameter SERVICE inventory in HA. This is
  initial operation only; long-term stability and the original source of
  `LOG DATA LOST` remain open. No firmware setting was changed by this hotfix.

## 1.1.6 — stability candidate (30 December 2026)

- Pace allowlisted read-only commands at 8 ms per byte; accept an indented terminal prompt without accepting missing, duplicate or interrupted command frames. Write acknowledgements and command allowlists are unchanged.
- Remove periodic long Help /all requests; report confirmed reads and recheck essential diagnostics on reconnection.
- Finish a partial SERVICE inventory before optional profiles/diagnostics; drop it on disconnect, busy state or failed read. Retry incomplete inventories at 30/60/120 seconds. Preserve confirmed display data only; never authorize from stale settings.
- Count successful measurement cycles and periodic SERVICE failures separately. All four diagnostic counters are reset-aware in Home Assistant.
- Keep MQTT topics, existing entity IDs, device layout, boost ceiling, timers, firmware settings and transactional storage safeguards intact.
- 198 local regression tests passed (including the 185 existing tests).
- Field validation pending: compare retry fraction and complete SERVICE refresh over a representative operating window. No claim of eliminated UART faults or a new firmware setting.

## 1.1.5 — 29 December 2026

- Fix stale version check in enable-control.sh (previously 1.1.3).
- Keep parent-device control discovery intact in monitoring mode; availability still gates commands.
- Add directly applied, double-read verified live RH and experimental CO2 setpoints under SERVICE.
- Separate, time-limited two-action global save and operator-confirmed power-cycle readback.
- Durable journal before each write; bounded retry of reads, no automatic write replay or old-proposal replay.
- Optional one-time installer control opt-in; regular HA operation requires no SSH.
- Field validation: operational controls returned in HA. Humidity changed
  from 65% to 70% through HA, read back at 70%, and was confirmed permanent
  after a separate save attempt and operator-confirmed DUCO power cycle.
  AUTO, no override, idle regulation and no core error were observed.
- Known limitation: periodic SERVICE inventory may temporarily be marked
  stale after a serial connection change; a fresh verified read is required
  for any subsequent setpoint write. CO2 and new boost durations remain
  experimental / not field-tested in this release confirmation.
- 185 regression tests passed locally.


## 1.1.4 — 29 December 2026

- Previous humidity test: the 65% RAM write succeeded; the node-specific
  save was uncertain, and actual power interruption restored 70%. The
  baseline was verified and archived without firmware writes.
- On the same firmware, DataInfo returned all eight modules OK and Help
  DataSave confirmed the command.
- Sensor setpoint commissioning now attempts DataSave once, only locally,
  after separate DATASAVE ALL consent and exact healthy module-layout and
  45-parameter checks. DataSave may save other unsaved board data; this is not
  a complete memory backup. Fan commissioning keeps its existing method.
- Retain the pending transaction even after a successful sensor save reply
  until actual power interruption plus fresh matching readback and operator
  confirmation. A save intent prohibits replay. Baseline acceptance and
  explicit restore recovery are read-only when the physical box already
  matches the expected post-cycle configuration.
- No MQTT-triggered persistent writes, changes to ventilation profiles or
  automatic re-enabling of active control.
- Field evidence: the humidity proposal changed 70% to 65% RH, all 45
  monitored settings matched, and DataSave was sent once; its acknowledgement
  timed out. After an operator-confirmed power interruption, the target
  still matched and all eight module descriptors reported OK. Read-only
  acceptance archived the transaction. The service restarted in monitoring
  mode with no pending or owned boost state. The boot counter was unchanged,
  so this is not automatic power-cycle detection.
- CO2 stayed at 800 ppm; CO2 writes, persistence and actual control response
  remain experimental and untested. This is not a measured airflow or
  room-humidity improvement claim.

## 1.1.3 — SERVICE discovery hotfix (validation build)

Live HA validation of 1.1.2 showed that service and profile entities were still
attached to the parent device. Correct the discovery schema: the
`child_device` mapping belongs inside `device` in single-component MQTT
discovery. Preserve discovery topics, unique IDs, all firmware read/write
logic, and the local commissioning gate. Child-device migration remains
to be verified on the live HA instance.


## 1.1.2 — SERVICE configuration (validation build)

- Move the service and native profile diagnostics into a linked MQTT SERVICE
  child device, preserving the original entity unique IDs/topics.
- Show humidity/CO2 hysteresis and humidity-rise flag, current inventory
  age and readout status. Preserve confirmed display data across incomplete
  rereads; no stale data authorises a proposal or write.
- Add non-optimistic, time-limited humidity/CO2 proposal numbers, a discard
  button and proposal-status sensor. A broker message only changes a private
  draft; firmware writes require a supervised local confirmation.
- Generalise the existing commissioning journal/verification to the two
  explicit setpoints, with baseline, identity and full 45-setting readback,
  recovery and no write replay. Keep the existing fan commissioning gates.
- Document every entity and the distinction between local controls, physical
  settings, proposals and readback. Live setpoint persistence and HA discovery
  were pending at this stage; see the later 1.1.4 evidence.


## 1.1.1 — test build

- Fix firmware stand parameters becoming unknown for up to 15 minutes after
  UART reconnection. Read profile parameters independently from optional
  diagnostics, with two matching reads after validating the board and core.
- Display the last confirmed settings with Actueel/Verouderd/Onbekend status
  and UTC confirmation timestamp; automatically retry incomplete reads after
  30 seconds and refresh on reconnect or every 15 minutes.
- Keep stale display values separate from the mandatory fresh control
  preflight. Existing MQTT topics, local settings, limits, timers and recovery
  gates are preserved.
- Direct SSH read on the known board confirmed 10/100% AUTO, 15/50/100%
  manual settings and 15 min firmware timeout. This is readback evidence,
  not validation of native manual-mode activation or hardware expiry.
- Field validation was pending at this stage; see 1.1.4.

## 1.1.0 — test build

- Boost settings support 0 to the locally verified ceiling (at most 98%) and
  15/30/45/60 min for every permitted positive percentage; zero means AUTO.
- Clear last-command feedback, without optimistic start or hidden retries.
- Read-only inventory of exact firmware manual-level parameters via
  NodeConfigGet 1. Named low/middle/high presets use fresh matching reads and
  the already verified percentage override, **not** a native MAN/CNT command.
- Independently adjustable local preset percentages, persistent locally; no
  firmware configuration writes. Explicit switching releases the previous
  owned override first; demand and local/physical limit checks remain.
- Existing device IDs, passwords, serial configuration, commissioning archive
  and ownership recovery preserved. Read-only default; field validation pending.

## 1.0.0 — 29 December 2026

- Consolidated monitoring, local control, diagnostics, commissioning, offline install/upgrade and rolling recovery.
- Default cap 80%; explicit supervised 90% and 98% ceilings, 1% resolution, firmware cap read twice before writes.
- Physical-board-bound ownership journal; invalid or legacy journal blocks writes for manual reconciliation.
- Strict local flag validation and maintenance locking; read-only health check; reproducible distribution and automated regression tests.
- Actual 0.7.1 hardware validation reached 80% with confirmed AUTO recovery. No field validation claimed for 90–98% or 1.0.0 itself.

## Compatibility and status

On 29 December 2026 the v0.3.1 live 40% / 15-minute boost started at
16:23:18 CET and returned to idle at 16:38:20 CET, raw override 255, target
10%, and about 366 rpm within 30 seconds; the timer reported zero. This
validates the observed timer cycle, not yet recovery after restart or MQTT/USB
loss. The v0.4.0 inventory still requires a real-box test.

The parser was tested offline against observed responses from a Silent
BMB-BASIC 2V3, firmware 14033.5.4.0 (115200 8N1 with a 4 ms inter-character
delay). On 29 December 2026, the initial 0.3-second USB serial settle time
caused a first-command timeout on this board. Increasing it to 2 seconds
resolved the observed installation failure; the physical Raspberry Pi then
started the service and all eight Home Assistant MQTT sensors received valid
measurements, including subsequent updates. Automatic startup after a reboot, MQTT reconnection and valid serial
measurements were observed on 0.1.x. A subsequent intermittent incomplete
serial response and unavailable HA sensors show that long-term stability is
not yet proven. The v0.2.0 service was subsequently observed in Home Assistant with
14 sensors. On the exact board/firmware above, a supervised direct serial
test on 29 December 2026 confirmed 40% override (371 to 873 rpm), followed
by release with value 255 and a return to a 10% target. The integrated
v0.3.1 reboot/disconnection recovery still requires live validation; the
observed MQTT boost and timer cycle passed as described above. Unit tests simulate these paths; they do not
prove physical fail-safe behavior. WAN-disconnected operation requires validation. Other models are not
claimed to be supported yet.
If required fields are missing or a reply is malformed, the gateway does not
publish guessed readings.

## Development

```sh
python3 -m unittest discover -s tests -v
bash -n install.sh
bash -n upgrade.sh
bash -n enable-control.sh
```

The unit tests use captured-format synthetic replies and require no hardware or
broker. The code is original. Technical references (no third-party code
included):

- [py-duco-mqtt](https://github.com/martenjacobs/py-duco-mqtt) (serial / MQTT approach)
- [Ventilation Web Tool protocol notes](https://github.com/arnemauer/ventilation-web-tool/blob/main/PROTOCOL.md)
- [Ducobox ESPEasy Plugin](https://github.com/arnemauer/Ducobox-ESPEasy-Plugin)

## Roadmap

- 0.2: firmware and component diagnostics, bounded serial retry (implemented).
- 0.3: opt-in, bounded boost and recovery (implemented, simulated tests passed;
  live integrated validation pending). v0.3.0 live tests received MQTT start requests but the immediate confirmation failed; AUTO recovery was observed. v0.3.1 adds bounded confirmation and explicit feedback. One board/firmware pair only.
- 0.4.0 test: read-only service inventory, local archives, HA diagnostic sensors.
- Later: supervised RPM/airflow characterisation and explicit opt-in commissioning
  with verified restore; native watchdog/expiry investigation and humidity automation.

Please report issues with firmware, board type, gateway version and a **redacted**
description of the failed step. Do not submit passwords, serial numbers, IP
addresses, raw unredacted logs or other personal data.

## v0.5.0 — local maximum-high-level commissioning preview

Current board firmware 14033.5.4.0 / BMB-BASIC 2V3 only. Changes are local,
not MQTT commands. Disable control first, upgrade, then run:

```sh
bash commission.sh --inspect
bash commission.sh --set 70
# after verifying the physical installation and the new readback:
bash commission.sh --restore
```

The operator chooses the exact value and confirms it locally. A maximum
increase of 10 percentage points per transaction and cap of 80% apply to
that preview. The v0.5.0 HA boost cap was 60%. Before any write, a private
exclusive journal captures the 45 observed values; the readback verifies
that only FanParaSet parameter 1 changed before NodeSaveData 1, and verifies
all 45 again afterward. NodeSaveData's acknowledgement and readback do not
prove persistence across a power cycle. A malformed or lost reply never
causes an automatic write retry. A pending transaction blocks more changes
and active MQTT control; restore uses the last matching board journal and
refuses unexpected differences. Journals contain a hashed board identity,
not the serial number. Do not delete the pending journal to bypass checks.
The serial protocol lacks transactional integrity; a garbled command could
have already affected configuration before detection. These 45 values are
not a full firmware backup. No factory reset or automatic calibration is
performed. Keep the physical control available and supervise operation.
Use measured airflow to commission the ventilation system; percentages are
not m³/h. Existing installation limits and manufacturer's guidance apply.


## v0.6.0 — verified boost ceiling and consolidated recovery

- The maximum selectable boost is the lowest of the actual MAX HIGH LEVEL,
  MAX FAN OUT and preview ceiling (80%), rounded down to a 5% step. Two
  identical full FanParaGet frames are required at opt-in and before every
  start. Failure blocks the start. The last verified ceiling is reported
  to HA; discovery updates if the limit changes. A lower limit never
  silently starts a lower boost in place of a higher requested boost.
- 65–80% is a supervised 15-minute preview. Boost and recovery use the
  existing ownership marker, time limit and verification. No writes at
  90/95/98%; those are possible future goals conditional on physical
  airflow, noise, operating limits and high-level stability.
- Parameters are not changed by upgrading. The last field-verified box
  setting was 80%, with 40% measured at 1056 rpm and 60% at 1468 rpm while
  AUTO returned correctly. Those are single samples, not calibrated flow.
  The new 65–80% commands still need live validation.
- Local read errors have at most three attempts; commissioning writes
  use 12 ms inter-character pacing and a 15 s reply deadline, once only.
  An exact echo and explicit Done are required. The known save CRC log may
  accompany Done but is not accepted by itself. This mitigates incomplete
  replies but has not been physically validated as a fix.
- Existing commissioning journals remain compatible. --inspect checks
  the pending target against all 45 settings, --finish saves an already
  verified target without reissuing FanParaSet, --accept archives a target
  after operator-confirmed actual box power interruption and fresh readback,
  without a DUCO write. BootCnt is shown for diagnosis, not used as sole
  persistence proof. --restore retains original recovery behavior.
  Never delete pending or owned markers to bypass safety.
- Upgrade from 0.5.0 after disabling control and confirming AUTO. Existing
  MQTT credentials, service identity, data directory and transaction
  archives are preserved. No new firmware parameter writes during upgrade.


## v0.7.0 — hardened serial framing and staged high preview

Live validation of v0.6.0 on one DucoBox Silent (29 December 2026):
70% target, 1696 rpm; 80% target, 1905 rpm. Both returned to AUTO with
raw override 255 and a target of 10% (approximately 400 rpm). Those
are observed speeds, not an airflow or motor safety certification.

- Read commands are paced at 8 ms per character (previously 4 ms).
  A standalone leading prompt or prompt-prefixed command echo is accepted;
  arbitrary preceding output, duplicate echoes, incomplete prompts,
  short byte writes and corrupt frames are rejected. The read deadline
  stays bounded. Read failures still reopen the serial port once for
  measurement; no boost or commissioning write is blindly repeated.
- If an AUTO write loses its acknowledgement during normal operation,
  reconnect, verify the supported board and confirm release with two
  fresh reads. If not confirmed, keep the recovery marker and retry
  through existing recovery handling. Shutdown retains the bounded
  existing recovery path. Optional service failures identify the command
  without exposing raw serial replies.
- Normal `bash enable-control.sh --enable` still caps at 80%. No parameter
  change occurs on installation or upgrade. 85/90% support requires a
  separately confirmed local high-preview opt-in and actual hardware
  limit readback twice. Above 60%, boosts are restricted to 15 minutes
  and supervised use. Recovery markers for 85/90% remain readable even
  when control is disabled. Neither 95% nor 98% is enabled in this build.
- Local commissioning accepts a maximum 10-percentage-point step up to
  90%, with an additional `AIRFLOW VERIFIED` confirmation above 80%.
  **Do not proceed above 80% until the permitted installation limit and
  airflow have been independently verified by appropriate measurement and
  commissioning.** An RPM observation alone does not establish m³/h.
  No changes to min RPM, fan output, humidity control or calibration.
- For a lost commissioning acknowledgement, `--inspect` first; if all
  45 settings match the intended target, `--finish` performs only the
  separate explicit save attempt. Uncertain replies do not automatically
  trigger another write. Existing journal / AUTO recovery remains intact.

Upgrade normally, then verify Home Assistant measurements and repeat a
supervised boost at the existing 80% limit before considering higher
operation. The high-preview code is not yet field validated. Software
unit tests cannot verify physical ventilation, persistence or hardware
behavior in the event of complete USB or Pi power loss.


## v0.7.1 — read-only retry before boost, precise logs

v0.7.0 reached MQTT and valid telemetry, but the live 80% request on
29 December 2026 failed with a TimeoutError without confirmed boost.
The box remained in AUTO. Optional FanParaGet and SensorCtrlParaGet
reads also had errors; the exact failed preflight command was not logged
in v0.7.0. The v0.7.1 changes do not claim a hardware fix.

- Return read pacing to the previously successful 4 ms and allow 350 ms
  between completed commands. Keep strict echo, prompt and readback checks.
- Before any override write, retry the complete read-only preflight once
  after reopening the UART on an I/O/parse failure. Revalidate physical
  board type/firmware, fresh measurements, core health, two matching fan
  limit reads and final AUTO state. An AUTO request, session change or
  expiry of the 35-second preflight window cancels authorization to write.
  A start is sent at most once; after a write error, use owned AUTO recovery.
- Log the failed stage and, for missing prompts, command name and received
  byte count; never log raw serial data. Optional diagnostic reads yield
  between commands if a control request arrives.
- Do not republish all discovery entities when verification temporarily
  fails; update control discovery only on a newly verified changed ceiling.
  An owned AUTO request can attempt verified release even if control is
  temporarily unverified or regular telemetry is unavailable.
- New tests cover read retry, cancellation, ownership, refusal and write
  non-replay. Hardware validation remains required; no new DUCO parameter
  changes or higher preview release during an ordinary upgrade.
