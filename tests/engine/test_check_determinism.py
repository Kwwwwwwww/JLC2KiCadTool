"""Step A: observation must ignore identities, never physical changes."""
from copy import deepcopy
import unittest
import sexpdata

from jlc2kicad_tool.native.check_determinism import board_snapshot, drc_multiset, delta


class DeterminismTests(unittest.TestCase):
    def board(self):
        # DAC native Edge.Cuts arc at the reported invalid_outline location.
        return sexpdata.loads('''(kicad_pcb
          (gr_arc (start 159.377 73.3995) (mid 159.374803 73.404803)
            (end 159.3695 73.407) (stroke (width 0.1) (type default))
            (layer "Edge.Cuts") (uuid "arc-a"))
          (footprint "example" (layer "F.Cu") (at 100 100) (uuid "fp-a")
            (property "Reference" "J1" (at 0 0))
            (pad "0" thru_hole circle (at 1 2) (size 1 1) (drill 0.5)
              (layers "*.Cu" "*.Mask") (net "GND") (uuid "pad-a")))
          (zone (net "GND") (layer "F.Cu") (uuid "zone-a")
            (polygon (pts (xy 1 1) (xy 2 1) (xy 2 2)))
            (filled_polygon (layer "F.Cu") (pts (xy 1 1) (xy 2 1) (xy 2 2)))))''')

    def test_random_uuid_and_object_order_are_not_geometry(self):
        a = self.board()
        b = sexpdata.loads(sexpdata.dumps(a).replace('-a', '-b'))
        b[1:] = reversed(b[1:])
        first, second = board_snapshot(a), board_snapshot(b)
        self.assertNotEqual(first['uuid_set'], second['uuid_set'])
        self.assertEqual(first['physical_multiset'], second['physical_multiset'])
        self.assertEqual(first['geometry_multiset'], second['geometry_multiset'])

    def test_edge_endpoint_net_and_filled_polygon_changes_detected(self):
        a = self.board()
        original = board_snapshot(a)
        for old, new in [('159.377', '159.3775'), ('"GND"', '"VCC"'),
                         ('(xy 2 2)', '(xy 2 2.000001)')]:
            b = sexpdata.loads(sexpdata.dumps(a).replace(old, new))
            self.assertTrue(delta(original['geometry_multiset'], board_snapshot(b)['geometry_multiset']))

    def test_duplicate_objects_not_collapsed(self):
        a = self.board()
        b = deepcopy(a)
        b.append(sexpdata.loads(sexpdata.dumps(a[1]).replace('arc-a', 'arc-b')))
        self.assertTrue(delta(board_snapshot(a)['geometry_multiset'], board_snapshot(b)['geometry_multiset']))

    def test_native_duplicate_uuid_kept_without_mutating_board(self):
        a = self.board()
        a.append(deepcopy(a[2]))
        original = deepcopy(a)
        snapshot = board_snapshot(a)
        self.assertEqual(a, original)
        self.assertTrue(snapshot['duplicate_uuids'])
        self.assertEqual(len(snapshot['physical_multiset']), 5)
        self.assertEqual(len(snapshot['geometry_multiset']), 4)

    def test_observed_dac_native_edge_variants_are_detected(self):
        # Consecutive DAC imports: ConnectBoardShapes produces these two ends
        # before Python postprocessing. Copper-only physical_snapshot misses it.
        a = sexpdata.loads('''(kicad_pcb (gr_line (start 159.383 73.899)
          (end 159.383 73.113) (stroke (width 0.203) (type default))
          (layer "Edge.Cuts") (uuid "edge-a")))''')
        b = sexpdata.loads(sexpdata.dumps(a).replace('(end 159.383 73.113)',
                                                    '(end 159.377 73.3995)'))
        first, second = board_snapshot(a), board_snapshot(b)
        self.assertEqual(first['physical_multiset'], second['physical_multiset'])
        self.assertTrue(delta(first['geometry_multiset'], second['geometry_multiset']))

    def test_drc_order_uuid_and_rounding(self):
        item = {'description': 'Track [GND]', 'pos': {'x': 1.000001, 'y': 2}, 'uuid': 'a'}
        entry = {'type': 'clearance', 'severity': 'error', 'items': [item, {'description': 'Pad 0', 'pos': {'x': 3, 'y': 4}}]}
        report = {'violations': [entry]}
        other = deepcopy(report)
        other['violations'][0]['items'].reverse()
        other['violations'][0]['items'][1]['uuid'] = 'b'
        other['violations'][0]['items'][1]['pos']['x'] = 1.000002
        self.assertEqual(drc_multiset(report), drc_multiset(other))
        other['violations'][0]['items'][1]['pos']['x'] = 1.0002
        self.assertNotEqual(drc_multiset(report), drc_multiset(other))
        self.assertNotEqual(drc_multiset(report), drc_multiset({'violations': [entry, entry]}))


if __name__ == '__main__':
    unittest.main()
