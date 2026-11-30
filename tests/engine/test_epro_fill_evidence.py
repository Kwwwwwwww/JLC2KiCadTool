import unittest
from shapely.geometry import box
from jlc2kicad_tool.conversion.repair.epro_fill_evidence import window_proof,both_endpoints_covered

class FillEvidenceTests(unittest.TestCase):
    def test_window_requires_local_xor_and_source_copper_exposure(self):
        window=box(0,0,2,2)
        self.assertTrue(window_proof(window,window,window)['verified'])
        self.assertFalse(window_proof(window,box(0,0,1,2),window)['verified'])
        self.assertFalse(window_proof(window,window,box(3,3,4,4))['verified'])
    def test_dangling_requires_both_endpoints_on_same_fixed_graphic(self):
        g=box(0,0,2,2)
        self.assertTrue(both_endpoints_covered(g,[.1,.1],[1,1]))
        self.assertFalse(both_endpoints_covered(g,[.1,.1],[3,1]))
        # Real short ARC has the same endpoint predicate; mid-point/length are
        # irrelevant to connectivity_data.cpp's TRACE_T/ARC_T endpoint check.
        self.assertTrue(both_endpoints_covered(box(117.30,72.75,117.33,72.78),[117.306,72.7625],[117.3165,72.7685]))
