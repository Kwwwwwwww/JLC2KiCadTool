import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from jlc2kicad_tool.conversion.schematic.enhancements.svg_page_identity import plot_identity, verify_page_exports


def drawing(body, marker=''):
    label = (f'<text>{marker}</text><g class="stroked-text"><desc>{marker}</desc>'
             '<path d="M0 0 L1 1"/></g>') if marker else ''
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 40 40">'
            f'{label}<text>{body}</text><path d="M3 4 L5 6"/></svg>')


class PageIdentityTests(unittest.TestCase):
    def check_exports(self, clean, proof):
        with tempfile.TemporaryDirectory() as tmp:
            audit = Path(tmp)
            directory = audit / 'plots'
            directory.mkdir()
            for filename, body in clean.items():
                (directory / filename).write_text(drawing(body), encoding='utf-8')

            def invoke(args, label):
                worksheet = args[args.index('--drawing-sheet')+1]
                prefix = re.search(r'(verify-[a-f0-9]+-)', worksheet.read_text()).group()
                for filename, (body, identity) in proof.items():
                    (worksheet.parent / filename).write_text(drawing(body, prefix+identity), encoding='utf-8')

            return verify_page_exports(SimpleNamespace(audit=audit, invoke=invoke), audit, 'test',
                                       directory, [('1','project.kicad_sch'),('2','sheet_01.kicad_sch')], [])

    def setUp(self):
        self.child = 'project-接口_A.svg'
        self.clean = {'project.svg':'root', self.child:'电源'}
        self.proof = {'project.svg':('root','project.kicad_sch|1'),
                      self.child:('电源','sheet_01.kicad_sch|2')}

    def test_native_identity_and_content(self):
        result = self.check_exports(self.clean, self.proof)
        self.assertEqual(result['sheet_01.kicad_sch'].name, self.child)

    def test_same_size_swapped(self):
        with self.assertRaisesRegex(ValueError, 'content differs'):
            self.check_exports({'project.svg':'电源', self.child:'root'}, self.proof)

    def test_inherited_transform_and_color_distinguish_otherwise_identical_pages(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'plot.svg'
            def signature(transform, color):
                path.write_text('<svg xmlns="http://www.w3.org/2000/svg">'
                                f'<g transform="{transform}" style="stroke:{color}">'
                                '<path d="M3 4 L5 6"/></g></svg>')
                return plot_identity(path)[1]
            original = signature('translate(0 0)', 'red')
            self.assertNotEqual(original, signature('translate(1 0)', 'red'))
            self.assertNotEqual(original, signature('translate(0 0)', 'blue'))

    def test_missing_extra_or_collapsed(self):
        for clean, proof in [({'project.svg':'root'}, self.proof),
                             ({**self.clean, 'extra.svg':'X'}, self.proof),
                             ({'project.svg':'root'}, {'project.svg':self.proof['project.svg']})]:
            with self.subTest(clean=clean), self.assertRaisesRegex(ValueError, 'file set'):
                self.check_exports(clean, proof)

    def test_wrong_page_or_duplicate_identity(self):
        for identity in ['sheet_01.kicad_sch|1', 'project.kicad_sch|1']:
            with self.subTest(identity=identity), self.assertRaisesRegex(ValueError, 'sheet identity'):
                self.check_exports(self.clean, {**self.proof, self.child:('电源',identity)})
