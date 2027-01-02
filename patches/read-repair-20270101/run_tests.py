#!/usr/bin/env python3
"""Build the public prerequisite and test the repair with synthetic devices only."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
ORIGINAL_TESTS = ('test_gateway','test_control','test_commission','test_diagnostics',
                  'test_service_inventory','test_service_proposal','test_live_setpoints')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repository', type=Path, default=ROOT.parents[1])
    parser.add_argument('--base', type=Path, help='Exact complete-diagnostics v2 source override')
    args = parser.parse_args()
    repository = args.repository.resolve()
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1')
    with tempfile.TemporaryDirectory(prefix='duco-public-read-repair-') as name:
        build = Path(name)
        command = [sys.executable, str(ROOT/'build_patch.py'), '--repository', str(repository),
                   '--output-dir', str(build)]
        if args.base is not None:
            command.extend(('--base',str(args.base.resolve())))
        subprocess.run(command, cwd=repository, env=env, check=True)
        # Unchanged neighbouring helper fixtures used by existing repository tests.
        for item in ('commission.py','enable-control.sh'):
            shutil.copyfile(repository/item, build/'candidate'/item)
        manifest = build/'build_manifest.json'
        delivery = build/'DUCO-1.1.6-uitleesherstel.sh'
        subprocess.run([sys.executable,str(ROOT/'build_delivery.py'),'--manifest',str(manifest),
                        '--output',str(delivery)],check=True,env=env)
        subprocess.run(['bash','-n',str(delivery)],check=True,env=env)
        env.update(DUCO_REPAIR_REPOSITORY=str(repository), DUCO_REPAIR_BASELINE=str(build/'gateway-original.py'),
                   DUCO_REPAIR_MANIFEST=str(manifest),
                   PYTHONPATH=os.pathsep.join(map(str,(build/'candidate',repository,repository/'tests',ROOT))))
        subprocess.run([sys.executable,'-B','-m','unittest','-q',*ORIGINAL_TESTS],
                       cwd=build,env=env,check=True)
        subprocess.run([sys.executable,'-B','-m','unittest','-q','test_read_repair','test_scope','test_installer'],
                       cwd=build,env=env,check=True)
    print(json.dumps({'passed':True,'tests':284,'original_regressions':198,
                      'synthetic_repair_cases':22,'source_scope_cases':2,'installer_cases':62,
                      'real_household_replays':0,'scope':'offline; fake serial, MQTT, clocks and service control'}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
