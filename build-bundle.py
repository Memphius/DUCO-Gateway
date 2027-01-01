#!/usr/bin/env python3
"""Build a deterministic offline installer from only the public source files."""
import base64
import gzip
import hashlib
import io
from pathlib import Path
import sys
import tarfile
import textwrap

ROOT = Path(__file__).resolve().parent
FILES = ("gateway.py", "commission.py", "install.sh", "upgrade.sh",
         "commission.sh", "enable-control.sh", "health.sh", "README.md",
         "CHANGELOG.md", "SECURITY.md", "LICENSE", ".gitignore",
         "build-bundle.py", "bundle-template.sh.in",
         "tests/test_gateway.py", "tests/test_control.py", "tests/test_commission.py",
         "tests/test_diagnostics.py", "tests/test_service_inventory.py", "tests/test_service_proposal.py", "tests/test_live_setpoints.py",
         'tests/test_diagnostics_patch.py',
         'tests/test_read_schedule.py',
         'patches/read-spread-20270101/DUCO-1.1.6-uitleesrust.sh',
         'patches/read-spread-20270101/LICENSE',
         'patches/read-spread-20270101/README.md',
         'patches/read-spread-20270101/background_loop.py.txt',
         'patches/read-spread-20270101/build_delivery.py',
         'patches/read-spread-20270101/build_manifest.json',
         'patches/read-spread-20270101/build_patch.py',
         'patches/read-spread-20270101/candidate/gateway.py',
         'patches/read-spread-20270101/gateway-original.py',
         'patches/read-spread-20270101/gateway-read-spread.patch',
         'patches/read-spread-20270101/installer_backend.py',
         'patches/read-spread-20270101/schedule_helper.py.txt',
         'patches/read-spread-20270101/source-verification.json',
         'patches/read-spread-20270101/test-results.json',
         'patches/read-spread-20270101/test_installer.py',
         )
if len(sys.argv) != 2:
    raise SystemExit("Usage: python3 build-bundle.py OUTPUT.sh")
raw = io.BytesIO()
with tarfile.open(fileobj=raw, mode="w", format=tarfile.USTAR_FORMAT) as tar:
    for name in sorted(FILES):
        data = (ROOT / name).read_bytes()
        info = tarfile.TarInfo(name)
        info.size = len(data)
        info.mode = 0o755 if name.endswith(".sh") else 0o644
        info.mtime = 0
        tar.addfile(info, io.BytesIO(data))
archive = gzip.compress(raw.getvalue(), compresslevel=9, mtime=0)
encoded = "\n".join(textwrap.wrap(base64.b64encode(archive).decode("ascii"), 76))
template = (ROOT / "bundle-template.sh.in").read_text()
assert template.count("@@ARCHIVE@@") == 1 and template.count("@@SHA256@@") == 1
script = template.replace("@@ARCHIVE@@", encoded).replace("@@SHA256@@", hashlib.sha256(archive).hexdigest())
out = Path(sys.argv[1])
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(script)
out.chmod(0o755)
print(f"Built {out.name}: {hashlib.sha256(out.read_bytes()).hexdigest()}")
