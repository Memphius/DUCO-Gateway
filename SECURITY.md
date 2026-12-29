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
- Active writes are restricted to node 1, defined boost values and AUTO
  recovery. Persistent settings are restricted to the separate local
  commissioning CLI. No automatic boost is started on boot.
- A Pi power loss or disconnected USB can leave a serial override active.
  Software recovery cannot replace a hardware-native timeout; supervise
  every live test and know the local means to restore normal ventilation.
- A journal is not a full hardware backup. Do not delete a pending marker or
  bypass the commissioning gate. Reconcile only on the original physical box.
- Never infer airflow from RPM or a percentage. Recommission with measured
  airflow and the permitted installation limits before enabling a higher cap.

Report software security defects privately to the maintainer, omitting secrets.
