from copy import deepcopy
import json
import math
from pathlib import Path
import tempfile
import unittest

import sexpdata

from jlc2kicad_tool.kicad.physical_geometry import physical_snapshot
from jlc2kicad_tool.kicad.kicad_document import nodes, one, read, set_value, value, write
from jlc2kicad_tool.conversion.repair.pcb_mask_clearance import (
    altium_mask_evidence, apply_mask_clearance, circular_keepout, drc_regression,
    offset_keepout, plan_mask_clearance, polygon_points, repair_mask_clearance,
    static_board_snapshot,
)


class MaskClearanceTests(unittest.TestCase):
    def test_static_snapshot_ignores_only_top_level_item_order(self):
        a = sexpdata.loads('''(kicad_pcb (version 20260101)
            (segment (uuid "a") (start 0 0) (end 1 1) (net "VDD"))
            (via (uuid "b") (at 1 1) (net "VDD")))''')
        b = deepcopy(a)
        b[2], b[3] = b[3], b[2]
        self.assertEqual(static_board_snapshot(a), static_board_snapshot(b))
        set_value(b[2], 'net', 'GND')
        self.assertNotEqual(static_board_snapshot(a), static_board_snapshot(b))

    def test_static_snapshot_keeps_multiplicity_and_outline_vertex_order(self):
        a = sexpdata.loads('''(kicad_pcb
            (zone (uuid "a") (polygon (pts (xy 0 0) (xy 1 0) (xy 1 1) (xy 0 1))))
            (segment (uuid "b") (start 0 0) (end 1 1)))''')
        b = deepcopy(a)
        b.append(deepcopy(b[-1]))
        self.assertNotEqual(static_board_snapshot(a), static_board_snapshot(b))
        b = deepcopy(a)
        points = one(one(b[1], 'polygon'), 'pts')
        points[2], points[3] = points[3], points[2]
        self.assertNotEqual(static_board_snapshot(a), static_board_snapshot(b))

    def fixture(self, side='F'):
        # Synthetic geometry only; no redistributable vendor design required.
        radius = 1.016 / math.cos(math.pi/24)
        points = [[round(20+radius*math.cos(i*math.tau/24), 6),
                   round(30+radius*math.sin(i*math.tau/24), 6)] for i in range(24)]
        xy = ' '.join(f'(xy {x} {y})' for x, y in points)
        board = sexpdata.loads(f'''(kicad_pcb
          (footprint "test" (uuid "fp") (at 20 30 90) (layer "{side}.Cu")
            (property "Reference" "OPTICAL7") (path "/root/symbol")
            (pad "1" smd circle (uuid "pad") (at 0 0 90) (size 1.016 1.016)
              (layers "{side}.Cu" "{side}.Mask") (solder_mask_margin 0.508))
            (zone (uuid "cutout") (layer "{side}.Cu")
              (keepout (tracks allowed) (copperpour not_allowed)) (polygon (pts {xy}))))
          (zone (uuid "pour") (layer "{side}.Cu") (net "GND")
            (polygon (pts (xy 0 0) (xy 50 0) (xy 50 50) (xy 0 50)))))''')
        violation = {'type': 'solder_mask_bridge', 'severity': 'error',
                     'items': [{'uuid': 'pad'}, {'uuid': 'pour'}]}
        drc = {'violations': [violation], 'unconnected_items': [], 'schematic_parity': []}
        evidence = {'OPTICAL7': [{'layer': side+'.Cu', 'polygon': points, 'source_region': 9,
                                  'source_pattern': 'FIDUCIAL_1mm'}]}
        return board, drc, evidence

    def test_both_sides_and_non_fid_reference_are_supported(self):
        for side in ('F', 'B'):
            board, drc, evidence = self.fixture(side)
            original = deepcopy(board)
            report = plan_mask_clearance(board, drc, evidence)
            self.assertEqual(board, original, 'Planning must be read-only')
            self.assertEqual(len(report['actions']), 1, report)
            self.assertEqual(report['unresolved'], [])
            action = report['actions'][0]
            self.assertAlmostEqual(action['after_gap_mm'] - action['before_gap_mm'], .01, places=5)

    def test_source_evidence_requires_fiducial_meaning_and_unique_source_cutout(self):
        source = {'components': [{'SOURCEDESIGNATOR': 'X1', 'PATTERN': 'FIDUCIAL_1mm'}],
                  'shape_regions': [{'index': 1, 'component_index': 0, 'layer': 32,
                      'properties': {'KIND': '1'}, 'hole_count': 0, 'curved': False,
                      'net_index': 65535, 'outline_mm': [[1, 2], [3, 4]]}]}
        result = altium_mask_evidence(source, [10, 20])
        self.assertEqual(result['X1'][0]['polygon'], [[11, 22], [13, 24]])
        self.assertEqual(result['X1'][0]['layer'], 'B.Cu')
        source['components'][0]['PATTERN'] = 'TESTPOINT'
        self.assertEqual(altium_mask_evidence(source, [10, 20]), {})
        source['components'][0]['PATTERN'] = 'FIDUCIAL'
        source['components'].append(deepcopy(source['components'][0]))
        self.assertEqual(altium_mask_evidence(source, [10, 20]), {})

    def test_missing_duplicate_or_shifted_source_evidence_is_not_guessed(self):
        board, drc, evidence = self.fixture()
        bad = deepcopy(evidence)
        bad['OPTICAL7'][0]['polygon'][0][0] += .1
        for item in ({}, bad, {'OPTICAL7': evidence['OPTICAL7']*2}):
            report = plan_mask_clearance(board, drc, item)
            self.assertEqual(report['actions'], [])
            self.assertTrue(report['unresolved'])

    def test_real_overlap_or_existing_clearance_is_not_precision_repair(self):
        for margin in (.4, .6):
            board, drc, evidence = self.fixture()
            set_value(nodes(nodes(board, 'footprint')[0], 'pad')[0], 'solder_mask_margin', margin)
            self.assertEqual(plan_mask_clearance(board, drc, evidence)['actions'], [])

    def test_electrical_multilayer_offcenter_and_ambiguous_pads_are_untouched(self):
        mutations = [lambda p: set_value(p, 'net', 'VDD'),
                     lambda p: set_value(p, 'layers', '*.Cu', '*.Mask'),
                     lambda p: set_value(p, 'at', .1, 0),
                     lambda p: p.__setitem__(3, sexpdata.Symbol('rect')),
                     lambda p: set_value(p, 'solder_mask_margin', 0)]
        for mutation in mutations:
            board, drc, evidence = self.fixture()
            mutation(nodes(nodes(board, 'footprint')[0], 'pad')[0])
            self.assertEqual(plan_mask_clearance(board, drc, evidence)['actions'], [])
        board, drc, evidence = self.fixture()
        fp = nodes(board, 'footprint')[0]
        fp.append(deepcopy(nodes(fp, 'pad')[0]))
        self.assertEqual(plan_mask_clearance(board, drc, evidence)['actions'], [])

    def test_does_not_fix_pad_to_track_or_unknown_errors(self):
        board, drc, evidence = self.fixture()
        drc['violations'][0]['items'][1]['uuid'] = 'track'
        self.assertEqual(plan_mask_clearance(board, drc, evidence)['actions'], [])
        drc['violations'][0]['type'] = 'clearance'
        self.assertEqual(plan_mask_clearance(board, drc, evidence)['unresolved'], [])

    def test_offset_accepts_both_windings_and_is_deterministic(self):
        board, _, _ = self.fixture()
        points = polygon_points(nodes(nodes(board, 'footprint')[0], 'zone')[0])
        forward = offset_keepout(points, [20, 30])[0]
        backward = offset_keepout(points[::-1], [20, 30])[0]
        self.assertEqual(forward, backward[::-1])
        self.assertEqual(forward, offset_keepout(points, [20, 30])[0])
        points[2], points[10] = points[10], points[2]
        with self.assertRaises(ValueError):
            circular_keepout(points, [20, 30])

    def test_apply_changes_only_approved_polygon_and_rejects_stale_proposal(self):
        board, drc, evidence = self.fixture()
        original = deepcopy(board)
        actions = plan_mask_clearance(board, drc, evidence)['actions']
        apply_mask_clearance(board, actions)
        self.assertNotEqual(physical_snapshot(original), physical_snapshot(board))
        zone = nodes(nodes(board, 'footprint')[0], 'zone')[0]
        with self.assertRaises(ValueError):
            apply_mask_clearance(board, actions)
        one(zone, 'polygon')[:] = one(nodes(nodes(original, 'footprint')[0], 'zone')[0], 'polygon')
        self.assertEqual(board, original)

    def test_second_pass_and_successful_drc_are_noops(self):
        board, drc, evidence = self.fixture()
        apply_mask_clearance(board, plan_mask_clearance(board, drc, evidence)['actions'])
        self.assertEqual(plan_mask_clearance(board, drc, evidence)['actions'], [])
        self.assertEqual(plan_mask_clearance(board, {'violations': []}, evidence)['status'], 'no_change')

    def test_multiple_pours_for_one_pad_produce_one_action(self):
        board, drc, evidence = self.fixture()
        drc['violations'] *= 2
        self.assertEqual(len(plan_mask_clearance(board, drc, evidence)['actions']), 1)

    def test_regression_gate_rejects_replaced_errors_warnings_connectivity(self):
        _, before, _ = self.fixture()
        self.assertEqual(drc_regression(before, {'violations': []}, {'pad'})['status'], 'success')
        self.assertEqual(drc_regression(before, before, {'pad'})['status'], 'error')
        for category in ('violations', 'unconnected_items', 'schematic_parity'):
            after = {category: [{'type': 'warning', 'severity': 'warning', 'items': [{'uuid': 'new'}]}]}
            self.assertEqual(drc_regression(before, after, set())['status'], 'error')

    def test_static_snapshot_ignores_fill_not_links_nets_or_masks(self):
        board, _, _ = self.fixture()
        snapshot = static_board_snapshot(board)
        zone = nodes(board, 'zone')[0]
        zone.append(sexpdata.loads('(filled_polygon (pts (xy 1 2)))'))
        self.assertEqual(snapshot, static_board_snapshot(board))
        set_value(nodes(board, 'footprint')[0], 'path', '/another/symbol')
        self.assertNotEqual(snapshot, static_board_snapshot(board))

    def transaction_fixture(self, output):
        board, drc, evidence = self.fixture()
        write(output / 'project.kicad_pcb', board)
        (output / 'drc.json').write_text(json.dumps(drc), encoding='utf-8')
        (output / 'footprint-extraction-report.json').write_text('{}', encoding='utf-8')
        (output / '.runtime').mkdir()
        (output / 'project-altium.pretty').mkdir()
        (output / 'project-altium.pretty/test.kicad_mod').write_text('original', encoding='utf-8')
        return evidence

    def call_transaction(self, output, evidence, command, policy='conservative'):
        return repair_mask_clearance(output, evidence, policy=policy, command=command,
                                     python=Path('python'), analysis_cli=Path('kicad-cli'),
                                     footprint_script=Path('extract'))

    def test_transaction_rolls_back_board_library_and_drc_on_failure(self):
        for failure in ('command', 'geometry', 'drc'):
            with tempfile.TemporaryDirectory() as tmp:
                output = Path(tmp)
                evidence = self.transaction_fixture(output)
                before = {p: p.read_bytes() for p in output.rglob('*') if p.is_file()}
                def command(name, args, **kwargs):
                    if name.startswith('extract'):
                        (output / 'project-altium.pretty/test.kicad_mod').write_text('changed', encoding='utf-8')
                        if failure == 'command':
                            raise RuntimeError('native load failed')
                    elif failure == 'geometry':
                        board = read(output / 'project.kicad_pcb')
                        set_value(nodes(board, 'footprint')[0], 'at', 1, 2)
                        write(output / 'project.kicad_pcb', board)
                    # For failure=drc leave the target error unresolved.
                with self.assertRaises((ValueError, RuntimeError)):
                    self.call_transaction(output, evidence, command)
                for path, contents in before.items():
                    self.assertEqual(contents, path.read_bytes())
                report = json.loads((output / 'pcb-mask-clearance-report.json').read_text())
                self.assertEqual(report['status'], 'rolled_back')

    def test_transaction_accepts_verified_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            evidence = self.transaction_fixture(output)
            def command(name, args, **kwargs):
                if name.startswith('drc'):
                    self.assertIn('--all-track-errors', args)
                    (output / 'drc.json').write_text('{"violations": []}', encoding='utf-8')
            report = self.call_transaction(output, evidence, command)
            self.assertEqual(report['status'], 'success')
            self.assertTrue(report['static_board_verified'])

    def test_off_policy_never_calls_backend_or_changes_board(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            evidence = self.transaction_fixture(output)
            before = (output / 'project.kicad_pcb').read_bytes()
            report = self.call_transaction(output, evidence, lambda *a, **k: self.fail('called'), policy='off')
            self.assertEqual(report['status'], 'disabled')
            self.assertEqual(before, (output / 'project.kicad_pcb').read_bytes())

