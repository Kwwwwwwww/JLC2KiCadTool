from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import NAMESPACE_URL
from jlc2kicad_tool.kicad.kicad_reconcile import _repair_unpaired_board_footprints, ReconcileJournal


class ReconcileIdentityTests(unittest.TestCase):
    def repair(self, start, uid='345fc657-788f-5adf-890e-d845739338cb'):
        text='(footprint "part"\n'+(f' (uuid "{uid}")\n' if uid else '')+' (property "Reference" "X1")\n)'
        node=SimpleNamespace(start=start,text=text)
        journal=ReconcileJournal()
        with patch('jlc2kicad_tool.kicad.kicad_reconcile._normalize_node_footprint',return_value=(text,'part','part')):
            _repair_unpaired_board_footprints(paired_refs=set(),source_pcb_by_ref={},
                project_namespace=NAMESPACE_URL,catalog={},
                generated=SimpleNamespace(board_locations={'X1':[node]}),journal=journal)
        return journal.board_replacements[0][1]

    def test_native_identity_survives_changed_file_position(self):
        self.assertEqual(self.repair(10),self.repair(10000))

    def test_missing_source_and_native_identity_rejected(self):
        with self.assertRaisesRegex(ValueError,'identity'):
            self.repair(10,'')
