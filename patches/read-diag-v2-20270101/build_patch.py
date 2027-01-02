"""Reproducibly add passive diagnostic hooks to the exact installed gateway."""
import argparse
import ast
import difflib
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BASE_SHA = '65dcd019fd80d939c7f1a45549c2d110847303a182857a3fb3b22a49615653dd'
PATCH_ID = 'duco-read-diag-20270101-2'
PATCHED_SHA = '00a6c9dc000e6820d4f4c9dee95b020ad358fcbf95945ce4a515ff5b61bd9b1d'
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--base', type=Path, default=ROOT.parents[1] / 'gateway.py',
                    help='Exact unpatched repository gateway.py')
parser.add_argument('--output-dir', type=Path, default=ROOT / 'build',
                    help='Directory for generated candidate, manifest and patch')
args = parser.parse_args()
base_bytes = args.base.read_bytes()
if hashlib.sha256(base_bytes).hexdigest() != BASE_SHA:
    raise SystemExit('Refused: baseline gateway.py SHA256 does not match ' + BASE_SHA)
base = base_bytes.decode('utf-8')
output = args.output_dir.resolve()
(output / 'candidate').mkdir(parents=True, exist_ok=True)
tree = ast.parse(base)
lines = base.splitlines(True)
nodes = {}
for n in tree.body:
    if isinstance(n, ast.FunctionDef):
        nodes[n.name] = n
    elif isinstance(n, ast.ClassDef):
        for f in n.body:
            if isinstance(f, ast.FunctionDef):
                nodes[n.name + '.' + f.name] = f

replacements = []


def change(before, after):
    assert before != after and base.count(before) == 1, before[:160]
    replacements.append(dict(before=before, after=after))


def block(name, transform):
    n = nodes[name]
    before = ''.join(lines[n.lineno-1:n.end_lineno])
    after = transform(before)
    change(before, after)


def put(s, before, after):
    assert s.count(before) == 1, before
    return s.replace(before, after, 1)


helper = (ROOT / 'diagnostics_v2_helper.py.txt').read_text()
change('def number(pattern, text):\n', helper + '\n\ndef number(pattern, text):\n')

operations = [
    'parse', 'parse_box', 'parse_diagnostic', 'parse_service_parameters',
    'parse_manual_profiles', 'SerialLink.measure', 'SerialLink.box',
    'SerialLink.compatible', 'SerialLink.diagnostics',
    'SerialLink.read_manual_profiles', 'SerialLink.read_boost_limit',
    'Controller.inspect', 'Controller.refresh_profiles', 'Controller.command',
    'Controller.restore', 'ServiceInventory.step', 'LiveSetpoints.tick',
]
for name in operations:
    n = nodes[name]
    definition = lines[n.lineno-1]
    prefix = definition[:len(definition)-len(definition.lstrip())]
    change(definition, prefix + '@_READ_DIAG_V2.observe(' + repr(name) + ')\n' + definition)


def exchange(s):
    first, body = s.split('\n', 1)
    body = put(body, '    received = bytearray()\n',
               '    received = bytearray()\n    _diag_sample.attach(received)\n')
    return (first + '\n    with _READ_DIAG_V2.exchange_scope(ser, command, read_only) as _diag_sample:\n'
            + ''.join('    ' + line if line.strip() else line for line in body.splitlines(True)))


block('exchange', exchange)


def profiles(s):
    s = put(s, '            if not self.link.compatible():\n',
            "            _READ_DIAG_V2.stage('compatibility')\n            if not self.link.compatible():\n")
    s = put(s, '            core = parse_diagnostic(',
            "            _READ_DIAG_V2.stage('core_check')\n            core = parse_diagnostic(")
    s = put(s, '            values = self.link.read_manual_profiles(cancelled=deferred)\n',
            "            _READ_DIAG_V2.stage('manual_profiles')\n            values = self.link.read_manual_profiles(cancelled=deferred)\n")
    s = put(s, '            self.cache_profiles(values)\n',
            "            _READ_DIAG_V2.stage('cache_profiles')\n            self.cache_profiles(values)\n")
    return put(s, '            self.profiles_failed = True\n',
               "            _READ_DIAG_V2.failure('Controller.refresh_profiles', err)\n            self.profiles_failed = True\n")


block('Controller.refresh_profiles', profiles)


def manual(s):
    s = put(s, '        first = parse_manual_profiles(',
            "        _READ_DIAG_V2.stage('first_profile_read')\n        first = parse_manual_profiles(")
    s = put(s, '        second = parse_manual_profiles(',
            "        _READ_DIAG_V2.stage('second_profile_read')\n        second = parse_manual_profiles(")
    s = put(s, '        if first != second:\n',
            "        _READ_DIAG_V2.stage('compare_profiles')\n        if first != second:\n            _READ_DIAG_V2.comparison('manual_profiles', first, second)\n")
    return s


block('SerialLink.read_manual_profiles', manual)


def limits(s):
    s = put(s, '        first = parse_service_parameters(',
            "        _READ_DIAG_V2.stage('first_limit_read')\n        first = parse_service_parameters(")
    s = put(s, '        second = parse_service_parameters(',
            "        _READ_DIAG_V2.stage('second_limit_read')\n        second = parse_service_parameters(")
    return put(s, '        if first != second:\n',
               "        _READ_DIAG_V2.stage('compare_limits')\n        if first != second:\n            _READ_DIAG_V2.comparison('boost_limits', first, second)\n")


block('SerialLink.read_boost_limit', limits)


def compatible(s):
    s = put(s, '        firmware = parse_diagnostic(',
            "        _READ_DIAG_V2.stage('firmware_read')\n        firmware = parse_diagnostic(")
    s = put(s, '        raw = exchange(',
            "        _READ_DIAG_V2.stage('board_read')\n        raw = exchange(")
    return put(s, '            return False\n',
               "            _READ_DIAG_V2.failure('SerialLink.compatible', ValueError('Compatibility mismatch'),\n"
               "                                  details={'firmware_ok': firmware.get('firmware') == '14033.5.4.0',\n"
               "                                           'board_ok': board.get('board') == 'DUCO BMB-BASIC 2V3',\n"
               "                                           'serial_count': len(serials)})\n"
               '            return False\n')


block('SerialLink.compatible', compatible)


def caught(s, operation, anchor, stage=None):
    call = "_READ_DIAG_V2.failure(" + repr(operation) + ", err"
    if stage is not None:
        call += ', stage=' + repr(stage)
    call += ')'
    prefix = anchor[:len(anchor)-len(anchor.lstrip())]
    return put(s, anchor, prefix + call + '\n' + anchor)


block('SerialLink.measure', lambda s: caught(s, 'SerialLink.measure',
      '                self.close()\n', 'before_retry'))
block('SerialLink.diagnostics', lambda s: caught(s, 'SerialLink.diagnostics',
      '                self.close()\n', 'core_check'))
block('ServiceInventory.step', lambda s: caught(
    put(s, '            self.groups[command] = parse_service_parameters(',
        "            _READ_DIAG_V2.stage('parameter_read')\n            self.groups[command] = parse_service_parameters("),
    'ServiceInventory.step', '            self.abort()\n            self.stale = self.error = True\n',
    'parameter_read'))

change('    _READ_DIAG.started()\n', '    _READ_DIAG.started()\n    _READ_DIAG_V2.started()\n')
change('            _READ_DIAG.port_opened(self.ser)\n',
       '            _READ_DIAG.port_opened(self.ser)\n            _READ_DIAG_V2.port_opened(self.ser)\n')
change("                        background.measured(link.ser, link.retries,\n                                            normal=not control.owned and not was_owned)\n",
       "                        background.measured(link.ser, link.retries,\n                                            normal=not control.owned and not was_owned)\n"
       "                        try:\n"
       "                            if _READ_DIAG_V2.active():\n"
       "                                _READ_DIAG_V2.checkpoint({\n"
       "                                    'successful_cycles': link.successful_cycles, 'serial_retries': link.retries,\n"
       "                                    'failed_cycles': link.failed_cycles, 'service_read_failures': inventory.failures,\n"
       "                                    'owned': control.owned, 'verified': control.verified,\n"
       "                                    'quiet_remaining_s': max(0, background.quiet_until - time.monotonic()),\n"
       "                                    'good_measurements': background.good_measurements,\n"
       "                                    'humidity': data['humidity'], 'fan_rpm': data['fan_rpm'],\n"
       "                                    'countdown': data['countdown'], 'override_raw': data['override_raw'],\n"
       "                                    'mode': data['mode']})\n"
       "                        except BaseException:\n"
       "                            pass\n")
change('                        last_control_avail = available\n',
       "                        _READ_DIAG_V2.availability(last_control_avail, available, control.verified,\n"
       "                                                   control.status, announced, enabled,\n"
       "                                                   control.maximum is not None, proposals.request is not None)\n"
       '                        last_control_avail = available\n')

candidate = base
for r in replacements:
    assert candidate.count(r['before']) == 1, r['before'][:160]
    candidate = candidate.replace(r['before'], r['after'], 1)
compile(candidate, 'gateway.py', 'exec')
if hashlib.sha256(candidate.encode()).hexdigest() != PATCHED_SHA:
    raise SystemExit('Refused: generated gateway.py differs from the reviewed patch')
(output / 'candidate/gateway.py').write_text(candidate)
manifest = dict(patch_id=PATCH_ID, base_sha=BASE_SHA,
                patched_sha=hashlib.sha256(candidate.encode()).hexdigest(),
                replacements=replacements)
(output / 'build_manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
(output / 'gateway-complete-diagnostics.patch').write_text(''.join(difflib.unified_diff(
    base.splitlines(True), candidate.splitlines(True), fromfile='gateway.py (read-spread)',
    tofile='gateway.py (complete passive diagnostics)')))
print(json.dumps({k:v for k,v in manifest.items() if k != 'replacements'}, indent=2))
