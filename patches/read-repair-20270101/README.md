# Early rejection of explicitly lost read output

Optional, exact-source repair for the 1.1.6 complete-diagnostics v2 candidate.
When an existing read-only transaction receives `LOG DATA LOST` or `LOGDATA LOST`,
the entire reply is rejected immediately as `ReadDataLostError(ValueError)`.
The caller retains its existing close/reopen and retry policy. This avoids
waiting for a prompt that may never arrive; the device's lost output remains
invalid and the underlying loss mechanism still requires investigation.

The repository root gateway remains the read-spread distribution baseline.
This module builds a separate candidate, retaining VERSION 1.1.6 and all
existing control, safety and persistence checks. It adds no console-setting
command, parameter write, device poll or diagnostic activation.

## Build and test

From the repository root:

```bash
python3 patches/read-repair-20270101/build_patch.py
python3 patches/read-repair-20270101/build_delivery.py
python3 patches/read-repair-20270101/run_tests.py
```

The default builder invokes the preceding public
`read-diag-v2-20270101/build_patch.py` locally, then checks the exact generated
v2 source before applying the four reviewed replacements. No network download,
application execution or production service action is needed to build or test.
Generated candidates, manifests, patches and installers stay under ignored
`build/` directories.

| Stage | SHA256 |
|---|---|
| Complete-diagnostics v2 input | `00a6c9dc000e6820d4f4c9dee95b020ad358fcbf95945ce4a515ff5b61bd9b1d` |
| Read-repair output | `763128fce3f38e20847800bcad42268083e2b74723e48529455d8a4047924a49` |

An existing exact v2 candidate can be supplied with `--base FILE`.
`build_patch.py` accepts `--repository DIR` and `--output-dir DIR` (`--output`
is an alias). `build_delivery.py` accepts `--manifest FILE` and `--output FILE`.
Defaults generate `build/candidate/gateway.py`, `build/build_manifest.json`
and `build/DUCO-1.1.6-uitleesherstel.sh`. Different source hashes or unexpected
patch results are refused.

The portable runner passed **284 offline tests**: 198 original repository
regressions, 22 synthetic transport/safety cases, two exact source-scope checks
and 62 installer/report cases. All frame inputs are constructed synthetic test
data; this public module contains no private household replay fixtures or
journals. Tests use fake serial ports, MQTT, clocks and service control. They
establish code behavior and provenance, not physical UART reliability.

## Apply to an existing matching gateway

Transfer the generated self-contained installer through your usual trusted
file-transfer method. Run it in idle AUTO without an owned boost or pending
commissioning/SERVICE transaction:

```bash
bash DUCO-1.1.6-uitleesherstel.sh --check
bash DUCO-1.1.6-uitleesherstel.sh --apply
```

Do not operate the gateway during the short installation. Apply requires the
exact v2 source, an active service, safe file ownership and the existing
maintenance lock. It verifies a source backup, normally stops/starts the
existing service once and replaces only the gateway source atomically.
The installer itself opens neither UART nor MQTT. The gateway retains its
normal startup and recovery behavior.

Acceptance requires a new invocation with the exact startup marker below,
a valid normal measurement and an actual source hash readback after startup:

```text
DUCO_READ_REPAIR patch=duco-read-repair-20270101-1 early_loss=1 console_write=0
```

Repeated apply preserves an already installed candidate without restarting it.
An uncertain outcome does not cause blind repeated start attempts. Normal idle
measurement timing is unchanged by this module; the low-rate module is separate.

## Report and rollback

```bash
bash DUCO-1.1.6-uitleesherstel.sh --report > DUCO-read-repair-report.json
bash DUCO-1.1.6-uitleesherstel.sh --rollback
```

Check and report read existing files, current-invocation journal records and
allowlisted service/host properties. They open no serial/MQTT connection and
read no configuration credentials. Reports retain bounded complete v2 events,
with at most 1000 selected rows and 2 MiB; omissions are explicit. Review reports
privately before sharing them.

Rollback restores the exact complete-diagnostics v2 source from
`/opt/duco-gateway/.read-repair-20270101/`. Existing configuration, control flags
and diagnostic activation files/deadlines are preserved. No firmware setting
or previous console mask is read, written or restored. Source edits and unsafe
or unknown backup states are refused rather than overwritten.
