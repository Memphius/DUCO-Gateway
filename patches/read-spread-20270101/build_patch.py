"""Build the exact optional-read scheduling delta; no device actions."""
from pathlib import Path
import hashlib
import json
import difflib

ROOT = Path(__file__).resolve().parent
base = (ROOT / 'gateway-original.py').read_text()
BASE_SHA = '0db300d5f2d752dfccee2e8a776042629322425f2f46f315eaae09294865818e'
assert hashlib.sha256(base.encode()).hexdigest() == BASE_SHA
replacements = []

def change(before, after):
    assert base.count(before) == 1, before
    replacements.append(dict(before=before, after=after))

change('_READ_DIAG = ReadDiagnostics(_read_diag_expiry())\n',
       '_READ_DIAG = ReadDiagnostics(_read_diag_expiry())\n\n' +
       (ROOT / 'schedule_helper.py.txt').read_text())
change('    _READ_DIAG.started()\n',
       '    _READ_DIAG.started()\n    LOG.info("DUCO_READ_SCHEDULE patch=duco-read-spread-20270101-1 quiet=60 good=2 optional_gap=10")\n')
change('    next_measure = next_diag = next_verify = 0\n',
       '    background = BackgroundReadSchedule()\n    next_measure = next_diag = next_verify = 0\n')
change('            now = time.monotonic()\n            inventory_attempted = False\n',
       '            now = time.monotonic()\n            background.begin_cycle(link.ser, link.retries)\n')
change('                        control.observe(data)\n                        next_measure = time.monotonic() + (5 if control.owned else (1 if was_owned else 25))\n',
       '                        control.observe(data)\n                        background.measured(link.ser, link.retries,\n                                            normal=not control.owned and not was_owned)\n                        next_measure = time.monotonic() + (5 if control.owned else (1 if was_owned else 25))\n')
change('                        LOG.warning("Meetcyclus overgeslagen: %s", type(err).__name__)\n',
       '                        background.failed(link.ser, link.retries)\n                        LOG.warning("Meetcyclus overgeslagen: %s", type(err).__name__)\n')
start = base.index('                        # One bounded read using fresh idle data.')
end = base.index('                        publish(SERVICE_BASE + "/state", json.dumps(inventory.display_state()))', start)
change(base[start:end],
       '''                        # Preserve the old local abort guards without doing a serial read.
                        if (control.owned or was_owned or bool(inbox.items)
                                or proposals.request is not None or data['mode'] != 'AUTO'
                                or data['override_raw'] != 255 or data['countdown'] != 0
                                or current_diag.get('firmware') != '14033.5.4.0'
                                or current_diag.get('board') != 'DUCO BMB-BASIC 2V3'
                                or current_diag.get('core_status') != 'no_error'):
                            inventory.abort()
                        # Publish existing display data; optional reads are scheduled below.
''')
start = base.index('                # Prioritize the six profile fields over optional diagnostics.')
end = base.index('            except Exception as err:\n                LOG.warning("Gateway cycle:', start)
change(base[start:end], (ROOT / 'background_loop.py.txt').read_text())
change('            except Exception as err:\n                LOG.warning("Gateway cycle: %s", type(err).__name__)\n',
       '            except Exception as err:\n                background.failed(link.ser, link.retries)\n                LOG.warning("Gateway cycle: %s", type(err).__name__)\n')
candidate = base
for r in replacements:
    assert candidate.count(r['before']) == 1
    candidate = candidate.replace(r['before'], r['after'], 1)
compile(candidate, 'gateway.py', 'exec')
(ROOT / 'candidate/gateway.py').write_text(candidate)
m = dict(patch_id='duco-read-spread-20270101-1', base_sha=BASE_SHA,
         patched_sha=hashlib.sha256(candidate.encode()).hexdigest(),
         replacements=replacements)
(ROOT / 'build_manifest.json').write_text(json.dumps(m, indent=2) + '\n')
(ROOT / 'gateway-read-spread.patch').write_text(''.join(difflib.unified_diff(
    base.splitlines(True), candidate.splitlines(True), fromfile='gateway.py (1.1.6 + diagnostic)',
    tofile='gateway.py (1.1.6 + optional-read scheduling)')))
print(json.dumps({k:v for k,v in m.items() if k != 'replacements'}, indent=2))
