import unittest
from shapely.geometry import box
from jlc2kicad_tool.verify.epro_copper_audit import connect_copper

class CopperTests(unittest.TestCase):
    def test_fractured_hole_removes_only_exact_opposite_bridges(self):
        from jlc2kicad_tool.verify.epro_copper_audit import unfracture
        ring=[(0,0),(4,0),(4,4),(0,4),(0,0),(1,1),(1,3),(3,3),(3,1),(1,1),(0,0)]
        self.assertAlmostEqual(unfracture(ring).area,12)
        with self.assertRaises(ValueError):unfracture([(0,0),(2,2),(0,2),(2,0)])
    def test_only_intersecting_same_layer_and_same_plated_identity_join(self):
        shapes=[dict(uuid='a',layer='F.Cu',geometry=box(0,0,1,1)),dict(uuid='via',layer='F.Cu',geometry=box(.5,0,1.5,1)),
                dict(uuid='via',layer='B.Cu',geometry=box(.5,0,1.5,1)),dict(uuid='b',layer='B.Cu',geometry=box(1,0,2,1)),
                dict(uuid='c',layer='In1.Cu',geometry=box(0,0,1,1)),dict(uuid='d',layer='F.Cu',geometry=box(3,0,4,1))]
        groups=connect_copper(shapes)
        self.assertEqual(groups['a'],groups['b']);self.assertNotEqual(groups['a'],groups['c']);self.assertNotEqual(groups['a'],groups['d'])
