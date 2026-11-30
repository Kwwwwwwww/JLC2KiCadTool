"""Source zero fineness disables optimization; positive widths stay unchanged."""
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID
import json,os,unittest
from sexpdata import loads
from shapely import Polygon,Point,union_all
from jlc2kicad_tool.conversion.pcb.epro2_board import _zone
from jlc2kicad_tool.conversion.pcb.epro2_geometry import pcb_xy
from jlc2kicad_tool.kicad.kicad_document import nodes,one,read,value,write
from jlc2kicad_tool.verify.kicad_drc import KiCadRunner
from jlc2kicad_tool.source.epro2 import Record,Epro2Error

def zone(fineness):
    points=[(2,2),(8,2),(8,5),(12,5),(12,2),(18,2),(18,8),(12,8),(12,5.05),(8,5.05),(8,8),(2,8)]
    path=[points[0][0]/.0254,-points[0][1]/.0254,'L']
    path.extend(v for x,y in [*points[1:],points[0]] for v in (x/.0254,-y/.0254))
    data={'pourType':{'pourType':'SOLID','fineness':fineness},'keepIsland':True,'order':1,'path':[path],'name':'test'}
    return _zone(Record('POUR','zone',1,1,data),pcb_xy,'F.Cu','N',str(UUID(int=1)))

class PourFinenessTest(unittest.TestCase):
    def test_zero_is_valid_and_positive_units_are_unchanged(self):
        self.assertEqual(value(zone(0),'min_thickness'),0)
        self.assertEqual(value(zone(8),'min_thickness'),.2032)

    def test_unknown_negative_or_unrepresentable_values_are_rejected(self):
        for bad in (-1,float('nan'),float('inf'),True,None,'0',.000001):
            with self.subTest(bad=bad),self.assertRaises((Epro2Error,KeyError)):
                zone(bad)

    @unittest.skipUnless(os.getenv('JLC_TEST_ORIGINAL_KICAD'),'original KiCad is opt-in')
    def test_zero_preserves_a_narrow_web_through_native_refill_and_reopen(self):
        with TemporaryDirectory() as temp:
            root=Path(temp)
            for fine,expected in ((0,True),(8,False)):
                folder=root/str(fine);folder.mkdir()
                board=loads('''(kicad_pcb (version 20260206) (generator pcbnew)
                    (general (thickness 1.6)) (paper "A4")
                    (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
                    (setup (pad_to_mask_clearance 0))
                    (gr_rect (start 0 0) (end 20 10) (stroke (width 0.05) (type default))
                        (fill none) (layer "Edge.Cuts") (uuid "00000000-0000-0000-0000-000000000002")))''')
                board.append(zone(fine));write(folder/'project.kicad_pcb',board)
                (folder/'project.kicad_pro').write_text('{}',encoding='utf8')
                runner=KiCadRunner(Path(os.environ['JLC_TEST_ORIGINAL_KICAD']),root/(str(fine)+'-work'))
                runner.analyse_saved(folder,'fill',parity=False,rpt=False)
                native,=nodes(read(folder/'project.kicad_pcb'),'zone')
                self.assertEqual(value(native,'min_thickness'),fine*.0254)
                polygons=[Polygon([p[1:] for p in one(fp,'pts')[1:]]) for fp in nodes(native,'filled_polygon')]
                self.assertTrue(polygons)
                self.assertEqual(union_all(polygons).covers(Point(10,5.025)),expected)
