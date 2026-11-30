import unittest

from jlc2kicad_tool.conversion.schematic.epro_schematic_editability import stabilize_schematic_metadata
from jlc2kicad_tool.kicad.kicad_document import nodes, prop, value
import sexpdata


class GeneratedSchematicIdentityTests(unittest.TestCase):
    def docs(self, tag, ref):
        load=sexpdata.loads
        board=load(f'(kicad_pcb (footprint "Lib:Part" (path "/sheet{tag}/physical") (uuid "physical-fp")))')
        project=load(f'(kicad_sch (uuid "root{tag}") (sheet (uuid "sheet{tag}") (property "Sheetfile" "a.kicad_sch")))')
        leaf=load(f'''(kicad_sch (uuid "leaf{tag}")
            (symbol (uuid "automatic{tag}") (lib_id "power:GND") (at 1 2 0) (unit 1) (on_board no)
                (property "Reference" "#{ref}") (property "Value" "GND")
                (pin "1" (uuid "pin{tag}"))
                (instances (project "project" (path "/root{tag}/sheet{tag}" (reference "#{ref}") (unit 1)))))
            (symbol (uuid "physical") (lib_id "lib:part") (unit 1) (at 3 4 0) (on_board yes)
                (property "Reference" "R1") (property "Value" "10k")
                (pin "1" (uuid "real-1-{tag}")) (pin "2" (uuid "real-2-{tag}"))))''')
        return board,project,{'a.kicad_sch':leaf}

    def test_generated_refs_and_sheet_paths_are_reproducible(self):
        a=self.docs('run1','PWR56')
        b=self.docs('run2','PWR4')
        symbol=next(s for s in nodes(b[2]['a.kicad_sch'],'symbol') if prop(s,'Reference')=='R1')
        symbol[-2:]=reversed(symbol[-2:])
        for tag,docs in enumerate((a,b)):
            box=sexpdata.loads(f'(rectangle (start 1 2) (end 2 3) (uuid "b{tag}"))')
            label=sexpdata.loads(f'(global_label "SCL" (at 3 4 0) (uuid "l{tag}"))')
            note=sexpdata.loads(f'(text "I2C" (at 1 1 0) (uuid "t{tag}"))')
            items=[box,label,note]
            docs[2]['a.kicad_sch'].extend(items if tag==0 else reversed(items))
        self.assertNotEqual(a,b)
        for docs in (a,b):
            report=stabilize_schematic_metadata('source-shared-schematic',*docs)
            self.assertEqual(report['automatic_references'],{'PWR':1})
            self.assertTrue(value(nodes(docs[0],'footprint')[0],'path').endswith('/physical'))
            self.assertIn('R1',{prop(s,'Reference') for s in nodes(docs[2]['a.kicad_sch'],'symbol')})
        self.assertEqual(a,b)

    def test_referenced_items_and_duplicate_pin_numbers_are_preserved(self):
        board,project,pages=self.docs('local','PWR2')
        page=pages['a.kicad_sch']
        page.extend(sexpdata.loads('((text "I2C" (uuid "item")) (group (members "item")))'))
        symbol=next(s for s in nodes(page,'symbol') if prop(s,'Reference')=='R1')
        nodes(symbol,'pin')[1][1]='1'
        previous=[value(p,'uuid') for p in nodes(symbol,'pin')]
        report=stabilize_schematic_metadata('source-shared-schematic',board,project,pages)
        self.assertEqual(value(nodes(page,'text')[0],'uuid'),'item')
        self.assertEqual([value(p,'uuid') for p in nodes(symbol,'pin')],previous)
        self.assertEqual(report['retained_unverified_metadata'],{'pin':2,'text':1})

    def test_physically_linked_pseudo_reference_is_rejected(self):
        board,project,pages=self.docs('trial','PWR56')
        footprint=nodes(board,'footprint')[0]
        footprint[2][1]='/sheettrial/automatictrial'
        with self.assertRaisesRegex(ValueError,'linked_to_pcb'):
            stabilize_schematic_metadata('source-shared-schematic',board,project,pages)
