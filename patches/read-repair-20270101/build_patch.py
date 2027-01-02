"""Build the narrow read-loss repair from the exact installed diagnostic source."""
import argparse
import ast
import difflib
import hashlib
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BASE_SHA = '00a6c9dc000e6820d4f4c9dee95b020ad358fcbf95945ce4a515ff5b61bd9b1d'
PATCH_ID = 'duco-read-repair-20270101-1'
PATCHED_SHA = '763128fce3f38e20847800bcad42268083e2b74723e48529455d8a4047924a49'
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--base', type=Path, help='Exact complete-diagnostics v2 gateway.py; generated when omitted')
parser.add_argument('--repository', type=Path, default=ROOT.parents[1], help='Public repository with the exact read-spread baseline')
parser.add_argument('--output-dir', '--output', dest='output_dir', type=Path, default=ROOT / 'build')
args = parser.parse_args()
output = args.output_dir.resolve()
output.mkdir(parents=True, exist_ok=True)
if args.base is None:
    prerequisite = output / 'prerequisite-v2'
    subprocess.run([sys.executable, str(ROOT.parent / 'read-diag-v2-20270101/build_patch.py'),
                    '--base', str(args.repository.resolve() / 'gateway.py'),
                    '--output-dir', str(prerequisite)], check=True)
    baseline = prerequisite / 'candidate/gateway.py'
else:
    baseline = args.base.resolve()
base_bytes = baseline.read_bytes()
if hashlib.sha256(base_bytes).hexdigest() != BASE_SHA:
    raise SystemExit('Refused: expected the exact complete-diagnostics v2 source ' + BASE_SHA)
base = base_bytes.decode('utf-8')
replacements = []

def change(before, after):
    assert before != after and base.count(before) == 1, before[:160]
    replacements.append({'before': before, 'after': after})

change(
    'def exchange(ser, command, cleanup=False, char_delay=0.004, timeout=8, read_only=False):\n',
    '''READ_REPAIR_PATCH = "duco-read-repair-20270101-1"


class ReadDataLostError(ValueError):
    """The device explicitly invalidated this read; never salvage its values."""


def exchange(ser, command, cleanup=False, char_delay=0.004, timeout=8, read_only=False):
''')

change(
    '            if len(received) > 16384:\n                raise ValueError("Te groot antwoord")\n',
    '''            if len(received) > 16384:
                raise ValueError("Te groot antwoord")
            # A loss marker already makes the entire read unusable. It can
            # straddle chunks and precede a counter/prompt that never arrives.
            # Keep the received prefix attached to existing bounded diagnostics;
            # the caller retains its existing close/reopen and retry policy.
            if read_only and (b"log data lost" in received.lower() or
                              b"logdata lost" in received.lower()):
                raise ReadDataLostError(f"{command}: LOG DATA LOST ({len(received)} bytes)")
''')

change(
    '''def safe_read_detail(err):
    if isinstance(err, TimeoutError):
        msg = str(err)
        for cmd in (*MEASURE_COMMANDS, *DIAGNOSTIC_COMMANDS, *SERVICE_COMMANDS, PROFILE_COMMAND):
            if re.fullmatch(re.escape(cmd) + r": incomplete prompt \\(\\d{1,5} bytes\\)", msg):
                return " (" + msg + ")"
    return ""
''',
    '''def safe_read_detail(err):
    if isinstance(err, (TimeoutError, ReadDataLostError)):
        msg = str(err)
        for cmd in (*MEASURE_COMMANDS, *DIAGNOSTIC_COMMANDS, *SERVICE_COMMANDS, PROFILE_COMMAND):
            suffix = (r": LOG DATA LOST \\(\\d{1,5} bytes\\)" if isinstance(err, ReadDataLostError)
                      else r": incomplete prompt \\(\\d{1,5} bytes\\)")
            if re.fullmatch(re.escape(cmd) + suffix, msg):
                return " (" + msg + ")"
    return ""
''')

change(
    '    _READ_DIAG_V2.started()\n',
    '''    _READ_DIAG_V2.started()
    LOG.info("DUCO_READ_REPAIR patch=duco-read-repair-20270101-1 early_loss=1 console_write=0")
''')

candidate = base
for r in replacements:
    assert candidate.count(r['before']) == 1
    candidate = candidate.replace(r['before'], r['after'], 1)
ast.parse(candidate)
reverse = candidate
for r in reversed(replacements):
    assert reverse.count(r['after']) == 1
    reverse = reverse.replace(r['after'], r['before'], 1)
assert reverse == base

if hashlib.sha256(candidate.encode()).hexdigest() != PATCHED_SHA:
    raise SystemExit('Refused: repair result differs from the reviewed candidate')
(output / 'candidate').mkdir(exist_ok=True)
(output / 'candidate/gateway.py').write_text(candidate)
(output / 'gateway-original.py').write_bytes(base_bytes)
manifest = {'patch_id': PATCH_ID, 'base_sha': BASE_SHA,
            'patched_sha': hashlib.sha256(candidate.encode()).hexdigest(),
            'replacements': replacements}
(output / 'build_manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
(output / 'gateway-read-repair.patch').write_text(''.join(difflib.unified_diff(
    base.splitlines(True), candidate.splitlines(True),
    fromfile='gateway-original.py', tofile='candidate/gateway.py')))
print(json.dumps({k:v for k,v in manifest.items() if k != 'replacements'}, indent=2))
