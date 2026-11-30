import unittest

from jlc2kicad_tool.conversion.schematic.epro_schematic_scope import drawing_frame, source_multi_units


class SourceSchematicScopeTests(unittest.TestCase):
    def test_probe_source_sheet_symbols_are_not_physical_devices(self):
        # Two real source .esym HEADs with type 20 and no PIN records.
        for name, sid in [('A_A4', '95e950809041437d9c31e25aefb4f27f'),
                          ('A_A3', 'e883cd34545849f1b2f6eb36f5dfc39b')]:
            attrs = {'Name': name, 'Symbol': sid, 'Convert to PCB': 'yes'}
            self.assertTrue(drawing_frame(20, [], attrs, {'Footprint': ''}))
            self.assertFalse(drawing_frame(20, [], {**attrs, 'Designator': 'X1'}, {}))
            self.assertFalse(drawing_frame(20, [['PIN']], attrs, {}))
            self.assertFalse(drawing_frame(2, [], attrs, {}))

    def test_taishan_units_require_shared_source_package_identity(self):
        units = [
            {'designator': 'U14', 'unique_id': 'gge1809', 'device_id': '0e44c9f2929ee516',
             'source_file': 'SHEET/design/16.esch', 'object_id': row, 'component_name': unit}
            for row, unit in [('e552', 'EMMC5.1'), ('e681', 'EMMC5.2')]]
        pcb = {'designator': 'U14', 'object_id': 'physical', 'unique_id': 'gge1809',
               'device_id': '0e44c9f2929ee516'}
        manifest = {'schematic_components': units, 'pcb_components': [pcb], 'pairs': []}
        pair = source_multi_units(manifest)['U14']
        self.assertEqual(pair['schematic_units'], units)
        units[1]['unique_id'] = 'another_physical_package'
        self.assertEqual(source_multi_units(manifest), {})
