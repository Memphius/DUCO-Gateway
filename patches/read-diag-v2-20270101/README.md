# Complete passive read diagnostics v2

Optional diagnostic update for the exact 1.1.6 read-spread candidate. This
captures missing serial evidence; **it does not fix or establish the cause of
`LOG DATA LOST`**. Subsequent field operation has shown retries and incomplete
SERVICE/profile reads after the earlier read-spread change.

The repository root gateway remains the exact read-spread baseline. This
directory reproducibly builds a separate, opt-in diagnostic candidate. Normal
installation or upgrade does not enable its 24-hour logging window.

## Build and test

From the repository root, with the existing Python test dependencies available:

```bash
python3 patches/read-diag-v2-20270101/build_patch.py
python3 patches/read-diag-v2-20270101/build_delivery.py
python3 patches/read-diag-v2-20270101/run_tests.py
```

The generated files are local build outputs, not checked-in copies of the
gateway. The exact baseline SHA256 is
`65dcd019fd80d939c7f1a45549c2d110847303a182857a3fb3b22a49615653dd`;
the generated diagnostic gateway SHA256 is
`00a6c9dc000e6820d4f4c9dee95b020ad358fcbf95945ce4a515ff5b61bd9b1d`.
Builds refuse a different baseline or unexpected output.

The private delivery passed 360 offline tests: 198 original regressions,
29 retained diagnostic tests, 25 retained scheduling tests, 37 new diagnostic
tests and 71 installer/report tests. The portable runner checks the generated
candidate with the repository's existing tests plus the new tests. Tests use
fake serial ports, clocks, MQTT and systemd; they do not prove physical UART
stability. Synthetic 97-byte fixtures test capture mechanics and do not
reconstruct an unrecorded real device reply.

## Apply to an existing matching gateway

Transfer the generated `DUCO-1.1.6-complete-diagnose.sh` to the gateway through
your usual trusted file transfer. Run in idle AUTO with no owned boost or
pending commissioning/SERVICE recovery:

```bash
bash DUCO-1.1.6-complete-diagnose.sh --check
bash DUCO-1.1.6-complete-diagnose.sh --apply
```

The self-contained script needs no network download. It guards the exact
source hash and maintenance state, verifies a backup, creates only its own
root-owned activation file, replaces the source atomically, and normally
stops/starts the existing service. Confirmation requires a new invocation,
the active v2 marker, a valid normal measurement and an actual source hash
readback after startup. Do not equate this with a permanent serial repair.
An uncertain result does not trigger repeated blind starts.

Repeated apply is idempotent and never renews the activation window. Check
and report modes do not change the source, activation or service. The
installer itself opens neither UART nor MQTT and sends no DUCO command.
The normal gateway retains its existing recovery behavior during shutdown.

## Evidence and bounds

The helper observes existing reads and exceptions. It records failing
SensorInfo/SensorCtrlInfo and allowlisted fan/parameter frames with at most
256 head bytes and 128 tail bytes, length, SHA256, duration and prompt/echo/
lost-output flags. A ring of 12 previous read metadata records and a bounded
operation chain distinguish normal measurements, mandatory safety inspection
and optional reads. Profile validation gets a fixed reason and phase; two
valid but different snapshots expose only allowlisted numeric differences.

Successful response contents, arbitrary exception messages and raw profile,
BoardInfo, SwVersion, Network and Help responses are excluded. There are no
new device reads, firmware setters or MQTT topics. Parser acceptance, the
8-second timeout, serial pacing, retries, intervals, optional scheduler,
authorization, safety inspection and Start/Stop/recovery remain unchanged.
VERSION stays 1.1.6 for existing local helper guards.

Activation is at most 24 hours, constrained by both the original absolute
expiry and monotonic elapsed time. The old diagnostic activation is not read,
extended or deleted. New logging is limited to 192 lines per process, with
category caps and at most 8192 UTF-8 bytes per structured event. A natural
restart resets the per-process volume caps but keeps the original absolute
expiry. After expiry only the extra logging stops; no automatic restart or
rollback occurs. Observer/logger errors must not replace the original result,
exception or measurement cycle.

## One read-only report

After a natural failure, or before available journal evidence is rotated:

```bash
bash DUCO-1.1.6-complete-diagnose.sh --report > DUCO-diagnoserapport.json
```

The report selects the **current InvocationID**, source hash, activation
status, presence of relevant flags, allowlisted service properties, existing
gateway journal records and available clock/kernel/throttling diagnostics.
It does not read MQTT credentials, open serial/MQTT, poll a device, change the
clock or follow a newly restarted invocation silently. Real-time and monotonic
journal timestamps are retained. The bounded query reserves the v2 events
separately so ordinary measurement lines cannot displace earlier fault
evidence. Output is at most 1000 journal rows and 2 MiB; omissions, unavailable
commands and truncation are explicit. Lost journal retention cannot be
reconstructed. Review reports privately before sharing them publicly.

## Rollback

```bash
bash DUCO-1.1.6-complete-diagnose.sh --rollback
```

The verified backup is under
`/opt/duco-gateway/.read-diag-20270101-v2/`. Rollback restores the exact
read-spread baseline and removes only its own unchanged v2 activation. It
refuses an unknown modified source or activation. The older diagnostic and
read-spread backups remain intact. No firmware setting is reverted or changed.
