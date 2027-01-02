#!/usr/bin/env python3
"""Build and validate the passive patch offline, without production services."""
import argparse
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent
# These two earlier-patch tests compare undecorated source to a pre-v2 AST.
# Run them unchanged against the repository baseline. The v2 test suite instead
# verifies every baseline AST node after removing only the exact reviewed hooks.
EARLIER_AST_TESTS = frozenset((
    'test_diagnostics_patch.FunctionalInvarianceTests.'
    'test_existing_parsers_and_control_logic_are_byte_for_byte_ast_equal',
    'test_read_schedule.SafetyInvarianceTests.'
    'test_safety_serial_parser_and_controller_code_unchanged',
))


def cases(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from cases(test)
        else:
            yield test


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repository', type=Path, default=ROOT.parents[1],
                        help='Repository containing gateway.py and existing tests')
    parser.add_argument('--base', type=Path, help='Exact unpatched gateway.py override')
    parser.add_argument('--base-tests', type=Path, help='Existing repository test directory override')
    parser.add_argument('--candidate-existing', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    repository = args.repository.resolve()
    baseline = (args.base or repository / 'gateway.py').resolve()
    base_tests = (args.base_tests or repository / 'tests').resolve()
    if args.candidate_existing:
        discovered = unittest.defaultTestLoader.discover(str(base_tests))
        selected = unittest.TestSuite(test for test in cases(discovered)
                                      if test.id() not in EARLIER_AST_TESTS)
        result = unittest.TextTestRunner(verbosity=1).run(selected)
        return 0 if result.wasSuccessful() else 1
    if not baseline.is_file() or not (base_tests / 'test_gateway.py').is_file():
        parser.error('An exact baseline and the existing gateway tests are required')
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1',
               DUCO_DIAG_REPOSITORY=str(repository), DUCO_DIAG_BASELINE=str(baseline),
               DUCO_DIAG_BASE_TESTS=str(base_tests))
    with tempfile.TemporaryDirectory(prefix='duco-read-diag-v2-tests-') as directory:
        build = Path(directory)
        subprocess.run([sys.executable, str(ROOT / 'build_patch.py'),
                        '--base', str(baseline), '--output-dir', str(build)], check=True, env=env)
        # Existing tests inspect this unchanged neighbouring control script.
        shutil.copyfile(repository / 'enable-control.sh', build / 'candidate/enable-control.sh')
        env['DUCO_DIAG_MANIFEST'] = str(build / 'build_manifest.json')
        subprocess.run([sys.executable, str(ROOT / 'build_delivery.py'),
                        '--manifest', env['DUCO_DIAG_MANIFEST'],
                        '--output', str(build / 'DUCO-1.1.6-complete-diagnose.sh')], check=True, env=env)
        subprocess.run(['bash', '-n', str(build / 'DUCO-1.1.6-complete-diagnose.sh')], check=True, env=env)
        baseline_env = dict(env, PYTHONPATH=os.pathsep.join(map(str, (repository, base_tests, ROOT))))
        print('Existing repository tests against the unchanged baseline:', flush=True)
        subprocess.run([sys.executable, '-m', 'unittest', 'discover',
                        '-s', str(base_tests), '-q'], check=True, env=baseline_env, cwd=build)
        candidate_env = dict(env, PYTHONPATH=os.pathsep.join(map(str, (
            build / 'candidate', repository, base_tests, ROOT))))
        print('Existing behaviour tests against the candidate (v2 owns AST invariance):', flush=True)
        subprocess.run([sys.executable, str(ROOT / 'run_tests.py'), '--candidate-existing',
                        '--repository', str(repository), '--base-tests', str(base_tests)],
                       check=True, env=candidate_env, cwd=build)
        print('Passive-v2 diagnostics and installer tests:', flush=True)
        subprocess.run([sys.executable, '-m', 'unittest', 'discover',
                        '-s', str(ROOT), '-p', 'test_*.py', '-q'],
                       check=True, env=candidate_env, cwd=build)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
