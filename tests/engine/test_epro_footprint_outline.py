from shapely.geometry import LineString
import unittest

from jlc2kicad_tool.conversion.repair.epro_footprint_outline import redundant_stroke


class FootprintOutlineTests(unittest.TestCase):
    def test_probe_connector_stroke_is_inside_the_existing_board_edge(self):
        edge=LineString([(100,0),(100,35)])
        segment=LineString([(100,1.201),(100,7.801)])
        self.assertTrue(redundant_stroke(segment,.254,edge,.254))

    def test_taishan_factory_rectangle_crosses_and_is_not_redundant(self):
        edge=LineString([(0,3),(0,54)])
        protrusion=LineString([(-1.48417,14.68409),(.01583,14.68409)])
        self.assertFalse(redundant_stroke(protrusion,.0254,edge,.127))
        overlap=LineString([(0,14.68409),(0,20.68409)])
        self.assertFalse(redundant_stroke(overlap,.255,edge,.127))
