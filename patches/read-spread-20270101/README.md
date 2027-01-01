# Exact-source 1.1.6 read-spread maintenance patch

This folder preserves the tested maintenance patch used to update an existing
1.1.6 diagnostic build. New installations should use the full candidate bundle
linked from the repository README. The root `gateway.py` already includes this
patch. Updating GitHub does not require reinstalling a working gateway.

The public gateway version remains 1.1.6. Patch identity is
`duco-read-spread-20270101-1`; the candidate SHA256 is
`65dcd019fd80d939c7f1a45549c2d110847303a182857a3fb3b22a49615653dd`.
Only the exact previously installed diagnostic source is accepted as a basis:
`0db300d5f2d752dfccee2e8a776042629322425f2f46f315eaae09294865818e`.

The scheduler requires 60 seconds and two successful normal measurements after
a failed cycle/session change before optional reads, and permits at most one
optional batch per new normal measurement, at least 10 seconds apart. Safety
inspection, normal measurements, parser/timeouts, writes and recovery retain
their existing behaviour. Profile/core batches still contain multiple reads.
The patch is a mitigation for optional recovery load; it does not prove that
the underlying cause of `LOG DATA LOST` has been removed.

## Maintenance installer

For the exact diagnosed installation only, in AUTO without an active owned
boost, open setting transaction or commissioning session:

```sh
bash DUCO-1.1.6-uitleesrust.sh --check
bash DUCO-1.1.6-uitleesrust.sh --apply
```

Do not operate the ventilation during the short installation. Apply creates a
verified source backup and performs a normal gateway service stop/start. The
installer sends no serial/MQTT command. Existing shutdown/recovery semantics
remain; the running controller can perform its usual recovery if a command
races with maintenance. Unknown hashes, unsafe paths and pending own actions
are refused. A fresh service invocation, the scheduling marker and a normal
valid measurement are required before reporting success.

The old diagnostic activation is not read, created, modified or extended by
this installer. The gateway still honours an already valid short-lived
activation. Expiry disables extra diagnostic logging, not the new scheduler.

Rollback restores the exact earlier diagnostic source, not a pristine 1.1.6:

```sh
bash DUCO-1.1.6-uitleesrust.sh --rollback
```

The previous diagnostic backup remains separate. An uncertain service outcome
does not cause blind repeated start attempts. Follow the installer result and
inspect existing service/journal state before taking another action.

## Reproducible source and offline tests

`gateway-original.py` is the exact maintenance baseline, `candidate/gateway.py`
the resulting source, `build_manifest.json` the exact replacements and
`gateway-read-spread.patch` their readable delta. Build scripts do not contact
or change a gateway. From this folder, they rebuild the candidate and offline
installer:

```sh
python3 build_patch.py
python3 build_delivery.py
```

From the repository root:

```sh
python3 -m unittest discover -s tests -q
python3 -m unittest discover -s patches/read-spread-20270101 -p test_installer.py -q
```

The public layout is tested separately after moving the existing tests. The
summary in `test-results.json` records 252 runtime/diagnostic/scheduling tests
plus 35 installer tests. Fake devices, MQTT, clocks and systemd are used; no
real serial port is opened. Original Controller, SerialLink, parser, SERVICE
and diagnostic implementations remain AST-equal to the verified baseline.
The self-contained installer bytes match the version used for the initial
field installation. Test success does not establish hardware reliability.
