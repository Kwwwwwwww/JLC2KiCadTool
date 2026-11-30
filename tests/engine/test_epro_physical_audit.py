import unittest
import sexpdata
from jlc2kicad_tool.verify.epro_physical_audit import pad_details,track_source_match

class PhysicalTests(unittest.TestCase):
    def test_custom_pad_size_uses_primitive_outline_not_anchor(self):
        f=sexpdata.loads('(footprint "f" (at 0 0) (layer "F.Cu"))')
        p=sexpdata.loads('(pad "1" smd custom (at 0 0) (size .000001 .000001) (layers "F.Cu") (primitives (gr_poly (pts (xy -1 -2) (xy 1 -2) (xy 1 2) (xy -1 2)) (width 0) (fill yes))) (uuid "p"))')
        self.assertEqual(pad_details(f,p)['size'],[2,4])
    def test_rotated_pad_and_drill(self):
        f=sexpdata.loads('(footprint "f" (at 10 20 90) (layer "F.Cu"))')
        p=sexpdata.loads('(pad "1" thru_hole circle (at 2 0 90) (size 3 3) (drill 1) (layers "*.Cu" "*.Mask") (uuid "p") (net "N"))')
        r=pad_details(f,p)
        self.assertAlmostEqual(r['position'][0],10);self.assertAlmostEqual(r['position'][1],18)
        self.assertEqual(r['drill'],[1,1])
    def test_source_line_match_requires_both_endpoints_net_width(self):
        s=sexpdata.loads('(segment (start 100 130) (end 100.254 130) (width .127) (layer "F.Cu") (net "N"))')
        r=['LINE','a',0,'N',1,0,0,10,0,5,0]
        self.assertEqual(track_source_match(s,[r],[100,130])['source_record'],r)
        for bad in ([r,r],[],[r[:3]+['OTHER']+r[4:]]):
            with self.assertRaises(ValueError):track_source_match(s,bad,[100,130])
