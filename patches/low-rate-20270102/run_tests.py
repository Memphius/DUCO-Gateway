#!/usr/bin/env python3
"""Rebuild the exact low-rate source and installer, then run offline tests."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
ORIGINAL_TESTS = (
    'test_gateway', 'test_control', 'test_commission', 'test_diagnostics',
    'test_service_inventory', 'test_service_proposal', 'test_live_setpoints',
)
EXPECTED_SOURCE = '176097a79ce89896a3413a15d4856063c733c1aee46025ff0fbbdbde698e5fcb'
EXPECTED_INSTALLER = '25e94bf30ab1590cb7ac644b9d4af099d46b3f691368e3e575ffbca53a5ba68c'


def run_suite(arguments, environment, cwd, expected):
    result = subprocess.run([sys.executable, '-B', '-m', 'unittest', '-q', *arguments],
                            env=environment, cwd=cwd, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    count = re.search(r'Ran (\d+) tests? in', result.stdout)
    actual = int(count.group(1)) if count else None
    if result.returncode or actual != expected:
        print(result.stdout)
        raise SystemExit('Offline suite failed or its test count changed')
    return actual


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repository', type=Path, default=ROOT.parents[1],
                        help='Repository containing gateway.py and existing tests')
    parser.add_argument('--base', type=Path, help='Exact read-repair gateway.py override')
    args = parser.parse_args()
    repository = args.repository.resolve()
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1')
    with tempfile.TemporaryDirectory(prefix='duco-low-rate-tests-') as directory:
        build = Path(directory)
        baseline = args.base.resolve() if args.base else build / 'prerequisite-repair/candidate/gateway.py'
        if args.base is None:
            repair = ROOT.parent / 'read-repair-20270101/build_patch.py'
            subprocess.run([sys.executable, '-B', str(repair), '--repository', str(repository),
                            '--output-dir', str(build / 'prerequisite-repair')], check=True, env=env)
        output = build / 'low-rate'
        subprocess.run([sys.executable, '-B', str(ROOT / 'build_patch.py'),
                        '--base', str(baseline), '--output-dir', str(output)], check=True, env=env)
        candidate = output / 'candidate/gateway.py'
        installer = output / 'DUCO-1.1.6-rustiger-uitlezen.sh'
        manifest = output / 'build_manifest.json'
        subprocess.run([sys.executable, '-B', str(ROOT / 'build_delivery.py'),
                        '--manifest', str(manifest), '--output', str(installer)], check=True, env=env)
        subprocess.run(['bash', '-n', str(installer)], check=True, env=env)
        source_sha = hashlib.sha256(candidate.read_bytes()).hexdigest()
        installer_sha = hashlib.sha256(installer.read_bytes()).hexdigest()
        if source_sha != EXPECTED_SOURCE or installer_sha != EXPECTED_INSTALLER:
            raise SystemExit('Rebuilt source or installer differs from the reviewed bytes')
        shutil.copyfile(repository / 'enable-control.sh', candidate.with_name('enable-control.sh'))
        paths = (output / 'candidate', repository, repository / 'tests', ROOT)
        test_env = dict(env, PYTHONPATH=os.pathsep.join(map(str, paths)),
                        DUCO_LOW_RATE_BASELINE=str(baseline),
                        DUCO_LOW_RATE_CANDIDATE=str(candidate), DUCO_LOW_RATE_MANIFEST=str(manifest))
        original = run_suite(ORIGINAL_TESTS, test_env, build, 198)
        # Put this module before repository tests for its local installer fixture.
        test_env['PYTHONPATH'] = os.pathsep.join(map(str, (ROOT, *paths)))
        specific = run_suite(('test_installer', 'test_low_rate'), test_env, build, 80)
        print(json.dumps({'tests': original + specific, 'all_passed': True,
                          'candidate_sha256': source_sha, 'installer_sha256': installer_sha,
                          'scope': 'Synthetic clocks, UART, MQTT and service fakes only'}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
