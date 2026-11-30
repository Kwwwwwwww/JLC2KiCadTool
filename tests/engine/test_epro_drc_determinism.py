import tempfile
import unittest
from pathlib import Path

from jlc2kicad_tool.native.backend import _local_environment
from jlc2kicad_tool.verify.epro_acceptance import classified_regression


class DrcDeterminismTests(unittest.TestCase):
    def report(self, witness, nets=('A', 'B'), aperture='window'):
        items = [{'uuid': aperture}, {'uuid': witness}]
        finding = {'type': 'solder_mask_bridge', 'severity': 'error', 'items': items}
        return {'violations': [finding], 'mask_aperture_exposures': {
            aperture: {'nets': list(nets), 'witnesses': ['first', 'second']}
        }}

    def test_only_proven_same_aperture_and_nets_share_witness_key(self):
        before = self.report('first')
        after = self.report('second', ('B', 'A'))
        self.assertEqual(classified_regression(before, after, lambda *_: None)['status'], 'success')
        for unverified in (self.report('unknown'), self.report('second', ('A', 'C')),
                           self.report('second', aperture='other')):
            with self.subTest(report=unverified):
                self.assertEqual(classified_regression(before, unverified, lambda *_: None)['status'], 'error')
        after['violations'] *= 2
        self.assertEqual(len(classified_regression(before, after, lambda *_: None)['unexplained']), 1)

    def test_runtime_config_is_scoped_and_enforces_one_worker(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            isolated = root / 'run'
            settings = isolated / 'kicad-config/10.0/kicad_advanced'
            settings.parent.mkdir(parents=True)
            settings.write_text('MaximumThreads=32\nOtherSetting=2\n', encoding='utf-8')
            env = _local_environment(isolated, root / 'runtime/bin/kicad-cli.exe')
            self.assertEqual(Path(env['KICAD_CONFIG_HOME']), settings.parents[1])
            self.assertEqual(settings.read_text(encoding='utf-8').splitlines(), ['OtherSetting=2', 'MaximumThreads=1'])
            self.assertFalse((root / 'runtime').exists())
