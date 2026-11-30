import tempfile
from pathlib import Path
import unittest
from jlc2kicad_tool.conversion.schematic.enhancements.native_svg_bounds import *

class BoundsTests(unittest.TestCase):
    def svg(self,body):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'test.svg'
            p.write_text('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 80">'
                         '<g style="fill:none;stroke:#000000;stroke-width:2;stroke-linecap:round;stroke-linejoin:round">'
                         +body+'</g></svg>',encoding='utf-8')
            return painted_bounds(p)

    def test_actual_glyph_paths_and_stroke_included(self):
        b=self.svg('<path d="M -2,-3 20,4 L 25,7"/>')
        self.assertEqual(b['paint_bbox_mm'],[-3,-4,26,8]);self.assertFalse(b['all_ink_inside'])
    def test_hidden_searchable_text_does_not_define_glyph_bounds(self):
        b=self.svg('<text x="-999" opacity="0">隐藏字</text><path d="M 5 5 L 6 6"/>')
        self.assertEqual(b['paint_bbox_mm'],[4,4,7,7])
    def test_visible_text_without_native_outline_rejected(self):
        with self.assertRaises(BoundsError):self.svg('<text>unmeasured</text>')
    def test_nested_transform_and_stroke(self):
        b=self.svg('<g transform="translate(10 20) scale(2)"><path d="M 0 0 L 1 1"/></g>')
        self.assertEqual(b['paint_bbox_mm'],[8,18,14,24])
    def test_rotate_around_anchor(self):
        x,y=point(transform('rotate(90 10 20)'),(11,20))
        self.assertAlmostEqual(x,10);self.assertAlmostEqual(y,21)
    def test_circle_and_rect(self):
        b=self.svg('<circle cx="10" cy="20" r="3"/><rect x="20" y="20" width="5" height="6"/>')
        self.assertEqual(b['paint_bbox_mm'],[6,16,26,27])
    def test_circular_arc_conservative_enclosure(self):
        b=path_box('M 0 0 A 5 5 0 0 1 10 0',IDENTITY)
        self.assertEqual(b,[0,-5,10,5])
    def test_unknown_commands_and_ellipse_rejected(self):
        for d in ('M 0 0 C 1 1 2 2 3 3','M 0 0 A 2 3 0 0 1 4 0','L 0 0','M 0'):
            with self.subTest(d=d):
                with self.assertRaises(BoundsError):path_box(d,IDENTITY)
    def test_external_image_and_clipping_rejected(self):
        for s in ('<image href="https://example.test/a.png"/>','<g clip-path="url(#clip)"><path d="M 0 0 1 1"/></g>'):
            with self.subTest(s=s):
                with self.assertRaises(BoundsError):self.svg(s)
    def test_invalid_transform_rejected(self):
        for t in ('translate(NaN 0)','translate(1 2) garbage','skewX(30)','scale(1e999)'):
            with self.subTest(t=t):
                with self.assertRaises(BoundsError):transform(t)
    def test_nonround_join_rejected(self):
        with self.assertRaises(BoundsError):self.svg('<path d="M 0 0 2 2" style="stroke-linejoin:miter"/>')
    def test_hidden_unknown_geometry_can_be_ignored(self):
        self.assertIsNone(self.svg('<g opacity="0"><unsupported/></g>')['paint_bbox_mm'])

if __name__=='__main__':unittest.main()
