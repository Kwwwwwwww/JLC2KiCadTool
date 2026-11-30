from types import SimpleNamespace
import unittest
from unittest.mock import patch

from jlc2kicad_tool.conversion.rules import epro2_boundary_reference as boundary
from jlc2kicad_tool.conversion.rules.epro2_map import PlannedRules, _matrix, rowscope
from jlc2kicad_tool.audit.shadow_ir import ShadowRuleIR
from jlc2kicad_tool.source.epro2 import Document, Epro2Error, Record


def capture(pcb):
    return ShadowRuleIR(pcb, [pcb], SimpleNamespace(nets=[], selectors=[], rules=[]), PlannedRules(), {})


class MaterializationTest(unittest.TestCase):
    def test_via_sources_share_records_and_isolate_layer_membership(self):
        pcb = Document("PCB", "pcb", 1)
        pcb.records.extend([
            Record("VIA", "both", 2, 2, {"viaType": "NORMAL", "unusedInnerLayers": [15, 16]}),
            Record("VIA", "first", 3, 3, {"viaType": "NORMAL", "unusedInnerLayers": [15]}),
            Record("VIA", "excluded", 4, 4, {"viaType": "BLIND", "unusedInnerLayers": [15]}),
            Record("LAYER", ("LAYER", 15), 5, 5, {}),
            Record("LAYER", ("LAYER", 16), 6, 6, {}),
        ])
        ir = capture(pcb)
        self.assertEqual(ir.via_record_edges, {})
        first = ir._via_land_inputs(15)
        second = ir._via_land_inputs(16)
        self.assertIs(ir._via_land_inputs(15), first)
        self.assertIs(first[0], second[0])
        self.assertEqual([ir.anchors[edge["id"]]["line"] for edge in first], [2, 3, 5])
        self.assertEqual([ir.anchors[edge["id"]]["line"] for edge in second], [2, 6])
        with self.assertRaisesRegex(ValueError, "empty VIA_LAND"):
            ir._via_land_inputs(17)

    def test_layout_rename_merge_and_delegation_keep_order_and_distinct_lists(self):
        ir = capture(Document("PCB", "example", 1))
        ir.blocks = {"a": {"x": [1]}, "b": {"y": [2]}, "c": {"x": [3]}, "native": {"x": [4]}}
        first = ir.blocks["a"]
        ir.layout_edits({"a": "target", "b": "target", "c": "target", "native": None}, "layout")
        self.assertIs(ir.blocks["target"], first)
        self.assertEqual(first, {"x": [1, 3], "y": [2]})
        self.assertEqual(ir.delegated[0]["source_clauses"], {"x": [4]})
        ir.finish_layout([("target", "size", "range"), ("target", "preferred", "opt")])
        self.assertIs(ir.blocks["size"][0], ir.blocks["preferred"][0])

    def test_matrix_condition_sharing_preserves_units_values_and_dynamic_names(self):
        def first_entry(name, mil, pours, relation):
            rule = SimpleNamespace(kind="SAFE", name=name, line=2)
            table = SimpleNamespace(layerId=1, content=[[mil] * (i + 1) for i in range(8)])
            plan = PlannedRules()
            _matrix(plan, rule, table, None, relation=relation, pours=pours, all_pours=pours)
            return plan.rules[0]

        first = first_entry("first", 1, (), "objects")
        second = first_entry("second", 2, (), "objects")
        self.assertIs(first["condition"], second["condition"])
        self.assertEqual((first["bounds"]["min"], second["bounds"]["min"]), ("0.025400", "0.050800"))
        self.assertNotEqual(first_entry("A", 1, ("z1",), "pour")["condition"],
                            first_entry("B", 1, ("z2",), "pour")["condition"])
        with self.assertRaises(Epro2Error):
            rowscope(7, "A", ("bad*",))

    def test_boundary_transaction_leaves_original_available_after_failure(self):
        plan = PlannedRules()
        row = {"bounds": {"min": 4}}
        plan.rules.append(row)
        plan.coverage.append(row)
        board = ["original"]

        def fail(candidate, board_candidate, details, cli, work, *, original_rules):
            self.assertIs(original_rules, plan.rules)
            self.assertIs(candidate.rules[0], candidate.coverage[0])
            candidate.rules[0]["bounds"]["min"] = 9
            self.assertEqual(original_rules[0]["bounds"]["min"], 4)
            raise Epro2Error("mock failed guard")

        with patch.object(boundary, "prepare", return_value=(["candidate"], {})), patch.object(boundary, "_adapt", fail):
            result = boundary.apply_boundary_references(plan, board, {"slots": ["slot"]}, boundary.EDITOR, None, None)
        self.assertEqual(result["blocked"], ["mock failed guard"])
        self.assertEqual(plan.coverage[0], {"bounds": {"min": 4}})
        self.assertEqual(board, ["original"])
