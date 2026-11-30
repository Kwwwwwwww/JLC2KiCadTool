from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile
import json
import unittest

from jlc2kicad_tool.conversion.schematic.epro_schematic_editability import apply_library_variants, repair_library_circles
from jlc2kicad_tool.kicad.kicad_document import nodes, one, prop
import sexpdata


class SourceTemplateVariantTests(unittest.TestCase):
    def test_source_proven_shared_silk_circle_uses_separate_library(self):
        # Two authored definitions with the same nickname. Their 59.99 and
        # 59.995 mil coordinates fall on opposite sides of the native tie.
        with TemporaryDirectory() as folder:
            root=Path(folder)
            source=root/'source.epro'
            with ZipFile(source,'w') as archive:
                for fid,x in [('id-a',59.99),('id-b',59.995)]:
                    data=[['CANVAS',0,0,'mil'],['POLY','e7',0,'',3,10,['CIRCLE',x,-65,5],0]]
                    archive.writestr(f'FOOTPRINT/{fid}.efoo','\n'.join(map(json.dumps,data)))
            table='(fp_lib_table (lib (name "local")(uri "${KIPRJMOD}/local.pretty")))'
            (root/'fp-lib-table').write_text(table,encoding='utf8')
            (root/'local.pretty').mkdir()
            lib=root/'local.pretty/Part.kicad_mod'
            circ=lambda x,y:f'(fp_circle (center {x} 1.651)(end {y} 1.651)(stroke (width 0.254))(layer "F.SilkS"))'
            lib.write_text('(footprint "Part" '+circ(1.524,1.651)+')',encoding='utf8')
            board=sexpdata.loads('(kicad_pcb '
                '(footprint "local:Part" (uuid "a")(path "/sheet/s1")(property "Reference" "U1")'
                +circ(1.5235,1.6505)+')'
                '(footprint "local:Part" (uuid "b")(property "Reference" "U2")'+circ(1.524,1.651)+'))')
            schematic=sexpdata.loads('(kicad_sch (symbol (uuid "s1")(property "Reference" "U1")'
                                     '(property "Footprint" "local:Part")))')
            scope={'components':{('sheet',ref):{'source_pair':{'pcb':{'footprint_id':fid}}}
                                 for ref,fid in [('U1','id-a'),('U2','id-b')]}}
            report={'violations':[{'type':'lib_footprint_mismatch','items':[{'uuid':'a'}]}]}
            actions,libraries=repair_library_circles(source,scope,board,report,root,permit_variants=True)
            self.assertEqual(len(actions),1)
            variant,=libraries.values()
            self.assertEqual(one(nodes(variant,'fp_circle')[0],'center')[1:],[1.5235,1.651])
            scope['components'][('sheet','U2')]['source_pair']['pcb']['footprint_id']='id-a'
            self.assertFalse(repair_library_circles(source,scope,board,report,root,permit_variants=True)[0])
            apply_library_variants(board,[schematic],actions)
            self.assertEqual(prop(nodes(schematic,'symbol')[0],'Footprint'),board[1][1])
            self.assertEqual(board[2][1],'local:Part')
            self.assertIn('1.524',lib.read_text(encoding='utf8'))
