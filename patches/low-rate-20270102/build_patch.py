"""Build only the normal idle cadence change from the exact read-repair source."""
import argparse
import ast
import difflib
import hashlib
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BASE_SHA = '763128fce3f38e20847800bcad42268083e2b74723e48529455d8a4047924a49'
PATCH_ID = 'duco-low-rate-20270102-1'
MARKER = 'DUCO_READ_LOW_RATE patch=duco-low-rate-20270102-1 idle=60 verifying=25 active=5 release=1 fault=5'
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--base', type=Path, help='Exact read-repair gateway.py (SHA256 763128fc...)')
parser.add_argument('--repository', type=Path, default=ROOT.parents[1], help='Repository containing the unchanged gateway.py')
parser.add_argument('--output-dir', '--output', type=Path, default=ROOT / 'build', help='Generated candidate, manifest and patch directory')
args = parser.parse_args()
base_path = args.base or ROOT.parent / 'read-repair-20270101/build/candidate/gateway.py'
if args.base is None and not base_path.is_file():
    prerequisite = ROOT.parent / 'read-repair-20270101'
    subprocess.run([sys.executable, str(prerequisite / 'build_patch.py'),
                    '--repository', str(args.repository), '--output-dir', str(prerequisite / 'build')], check=True)
base_bytes = base_path.read_bytes()
if hashlib.sha256(base_bytes).hexdigest() != BASE_SHA:
    raise SystemExit('Refused: baseline gateway.py SHA256 does not match ' + BASE_SHA)
base = base_bytes.decode('utf-8')
output = args.output_dir.resolve()
output.mkdir(parents=True, exist_ok=True)
assert hashlib.sha256(base.encode()).hexdigest() == BASE_SHA
replacements = [
    {'before': '                        next_measure = time.monotonic() + (5 if control.owned else (1 if was_owned else 25))\n',
     'after': '                        next_measure = time.monotonic() + (5 if control.owned else (1 if was_owned else (60 if control.verified and control.status == \'idle\' else 25)))\n'},
    {'before': '    LOG.info("DUCO_READ_REPAIR patch=duco-read-repair-20270101-1 early_loss=1 console_write=0")\n',
     'after': '    LOG.info("DUCO_READ_REPAIR patch=duco-read-repair-20270101-1 early_loss=1 console_write=0")\n'
              + '    LOG.info("' + MARKER + '")\n'},
]
candidate = base
for item in replacements:
    assert candidate.count(item['before']) == 1
    candidate = candidate.replace(item['before'], item['after'], 1)
ast.parse(candidate)
compile(candidate, 'gateway.py', 'exec', dont_inherit=True)
reverse = candidate
for item in reversed(replacements):
    assert reverse.count(item['after']) == 1
    reverse = reverse.replace(item['after'], item['before'], 1)
assert reverse == base
(output / 'candidate').mkdir(exist_ok=True)
assert hashlib.sha256(candidate.encode()).hexdigest() == '176097a79ce89896a3413a15d4856063c733c1aee46025ff0fbbdbde698e5fcb'
(output / 'candidate/gateway.py').write_text(candidate)
(output / 'gateway-original.py').write_bytes(base_bytes)
manifest = {'patch_id': PATCH_ID, 'base_sha': BASE_SHA,
            'patched_sha': hashlib.sha256(candidate.encode()).hexdigest(),
            'replacements': replacements}
(output / 'build_manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
(output / 'gateway-low-rate.patch').write_text(''.join(difflib.unified_diff(
    base.splitlines(True), candidate.splitlines(True), fromfile='gateway-original.py', tofile='candidate/gateway.py')))
print(json.dumps({k:v for k,v in manifest.items() if k != 'replacements'}, indent=2))
