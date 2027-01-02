"""Exact public-source provenance; no household frame fixtures or live services."""
import ast
import hashlib
import json
import os
from pathlib import Path
import unittest
import gateway

HERE = Path(__file__).resolve().parent
BASE = Path(os.environ.get('DUCO_REPAIR_BASELINE', str(HERE / 'build/gateway-original.py')))
MANIFEST = Path(os.environ.get('DUCO_REPAIR_MANIFEST', str(HERE / 'build/build_manifest.json')))


class SourceScopeTests(unittest.TestCase):
    def test_exact_reviewed_source_and_four_block_inverse(self):
        manifest = json.loads(MANIFEST.read_text())
        baseline = BASE.read_text()
        candidate = Path(gateway.__file__).read_text()
        self.assertEqual(hashlib.sha256(baseline.encode()).hexdigest(),
                         '00a6c9dc000e6820d4f4c9dee95b020ad358fcbf95945ce4a515ff5b61bd9b1d')
        self.assertEqual(hashlib.sha256(candidate.encode()).hexdigest(),
                         '763128fce3f38e20847800bcad42268083e2b74723e48529455d8a4047924a49')
        self.assertEqual(len(manifest['replacements']), 4)
        for entry in reversed(manifest['replacements']):
            self.assertEqual(candidate.count(entry['after']), 1)
            candidate = candidate.replace(entry['after'], entry['before'], 1)
        self.assertEqual(candidate, baseline)

    def test_only_reviewed_transport_detail_and_marker_definitions_change(self):
        before, after = ast.parse(BASE.read_text()), ast.parse(Path(gateway.__file__).read_text())
        dump = lambda n: ast.dump(n, include_attributes=False)
        named = lambda nodes: {n.name:n for n in nodes if isinstance(n,(ast.ClassDef,ast.FunctionDef))}
        old, new = named(before.body), named(after.body)
        self.assertEqual(set(new)-set(old), {'ReadDataLostError'})
        for name in set(old)-{'exchange','safe_read_detail','run'}:
            self.assertEqual(dump(old[name]), dump(new[name]), name)
        constants = lambda nodes: [dump(n) for n in nodes if isinstance(n,(ast.Assign,ast.AnnAssign))]
        filtered = [n for n in after.body if not (isinstance(n,ast.Assign) and len(n.targets)==1
                    and isinstance(n.targets[0],ast.Name) and n.targets[0].id=='READ_REPAIR_PATCH')]
        self.assertEqual(constants(before.body), constants(filtered))


if __name__ == '__main__':
    unittest.main()
