# Security and safe operation

This is independent software for the local DUCO USB service interface. Only
the documented BMB-BASIC 2V3 / 14033.5.4.0 pair has observed live control
evidence. The default installation is monitoring only. No cloud dependency.

- Limit TCP MQTT access to the gateway and HA, with a dedicated authenticated
  account and topic ACLs. MQTT 1883 is unencrypted; use a trusted segmented LAN.
  Never expose MQTT or SSH to the Internet. Allow only the broker and authorised
  administration access through the firewall.
- Do not publish retained actuator commands. Do not share broker credentials,
  addresses, serial numbers, raw logs or transaction archives in public issues.
- Active writes are restricted to verified node-1 boost/AUTO and the two
  bounded live SERVICE setpoints. A durable journal precedes each write;
  readback is verified without replay. Regular edits do not persist data.
  Global DataSave requires a separate two-action, short-lived HA confirmation
  and fresh inventory/module checks. No generic serial or shell commands
  are exposed. Local preset preferences are not DUCO parameters. Zero
  percent is AUTO, not a fan stop. Positive starts check current demand,
  physical limit and local ceiling. No automatic boost starts on boot.
  Restrict SERVICE and control publishing to trusted HA administrators.
- A stale firmware-profile display is informational only and never permits a
  write. A named profile requires freshly verified hardware and matching reads.
  The gateway does not assume a native MAN/CNT timer or send guessed commands.
- A Pi power loss or disconnected USB can leave a serial override active.
  Software recovery cannot replace a hardware-native timeout; supervise
  every live test and know the local means to restore normal ventilation.
  Extended high-level 30–60 minute boosts have not been field-validated.
- Sensor commissioning's experimental DataSave can commit all current board
  data, not just the changed setting. Do not use it with other unsaved service
  changes. An acknowledged save leaves recovery pending until a confirmed
  physical power cycle and matching readback. Never replay a recorded save.
  One humidity change (70% to 65%) persisted after an operator-confirmed
  power interruption despite an uncertain save acknowledgement. CO2 writes
  and persistence have not been tested; keep them experimental.
- A journal is not a full hardware backup. Do not delete a pending marker or
  bypass the commissioning gate. Reconcile only on the original physical box.
- Never infer airflow from RPM or a percentage. Recommission with measured
  airflow and the permitted installation limits before enabling a higher cap.

Report software security defects privately to the maintainer, omitting secrets.
