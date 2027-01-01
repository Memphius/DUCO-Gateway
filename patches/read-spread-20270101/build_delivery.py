"""Assemble the private, offline installer after successful reviews/tests."""
import base64
import hashlib
import json
from pathlib import Path
import zlib

root = Path(__file__).resolve().parent
files = {name: (root / name).read_text() for name in
         ['installer_backend.py', 'build_manifest.json']}
payload = json.dumps(files, ensure_ascii=True, separators=(',', ':')).encode()
encoded = base64.b64encode(zlib.compress(payload, 9)).decode()
digest = hashlib.sha256(payload).hexdigest()
template = '''#!/usr/bin/env bash
# DUCO 1.1.6 optional-read scheduling; offline, exact-source guarded.
set -euo pipefail
umask 077
if [[ $# -gt 1 ]]; then
    echo "Gebruik: bash $0 [--check|--apply|--rollback]"; exit 2
fi
duco_patch_mode=${1:---check}
case "$duco_patch_mode" in
    --check|--apply|--rollback) ;;
    *) echo "Onbekende optie: gebruik --check, --apply of --rollback."; exit 2 ;;
esac
duco_patch_stage=$(mktemp -d)
trap 'rm -rf -- "$duco_patch_stage"' EXIT
/usr/bin/python3 - "$duco_patch_stage" <<'DUCO_DECODE'
import base64, hashlib, json, pathlib, sys, zlib
raw = zlib.decompress(base64.b64decode('__PAYLOAD__'))
if hashlib.sha256(raw).hexdigest() != '__DIGEST__':
    raise SystemExit('STOP: uitleesrustpakket beschadigd')
files = json.loads(raw)
if set(files) != {'installer_backend.py', 'build_manifest.json'}:
    raise SystemExit('STOP: onbekende pakketinhoud')
root = pathlib.Path(sys.argv[1])
for name, text in files.items():
    (root / name).write_text(text, encoding='utf-8')
DUCO_DECODE
if [[ $(id -u) == 0 ]]; then
    /usr/bin/python3 -B "$duco_patch_stage/installer_backend.py" \
        --manifest "$duco_patch_stage/build_manifest.json" "$duco_patch_mode"
else
    sudo /usr/bin/python3 -B "$duco_patch_stage/installer_backend.py" \
        --manifest "$duco_patch_stage/build_manifest.json" "$duco_patch_mode"
fi
'''
target = root / 'DUCO-1.1.6-uitleesrust.sh'
target.write_text(template.replace('__PAYLOAD__', encoded).replace('__DIGEST__', digest))
target.chmod(0o700)
print(json.dumps({'file': str(target), 'bytes': target.stat().st_size,
                  'sha256': hashlib.sha256(target.read_bytes()).hexdigest()}))
