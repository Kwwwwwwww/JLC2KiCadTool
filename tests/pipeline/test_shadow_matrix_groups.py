import unittest
from types import SimpleNamespace as NS

from jlc2kicad_tool.audit.shadow_ir import ShadowRuleIR, _SourceLines
from jlc2kicad_tool.source.epro2 import Document, Record
from test_shadow_rule_ir import fixture


class MatrixAndSelectorSharingTest(unittest.TestCase):
    def test_line_membership_is_lazy_and_repeated_line_keeps_last_record_and_owner(self):
        pcb, model, plan, _ = fixture()
        first = Record("REGION", "A", 1, 99, {})
        last = Record("FILL", "B", 2, 99, {})
        other = Document("FOOTPRINT", "fp", 98, [first, last])
        pcb.records.append(Record("NET", ("NET", "A"), 3, 99, {}))
        index = _SourceLines(iter([pcb, other]))
        self.assertIn(99, index)
        self.assertNotIn(999, index)
        self.assertEqual(index.records, {})
        self.assertEqual(index[99], (other, last))
        self.assertEqual(len(index.records), 1)
        with self.assertRaises(KeyError):
            index[999]

    def test_shared_layout_retains_source_identity_value_role_and_target_list(self):
        pcb, model, plan, _ = fixture()
        ir = ShadowRuleIR(pcb, [pcb], model, plan, {})
        self.assertIs(ir.matrix_tables[2, 1].row_starts, ir.matrix_tables[3, 1].row_starts)
        first = ir._cell(2, 1, 7, 0, "selected_matrix")
        second = ir._cell(3, 1, 7, 0, "selected_matrix")
        self.assertIs(first, ir._cell(2, 9, 7, 0, "selected_matrix"))  # ALL
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual((first["value"], second["value"]), (10, 4))
        self.assertIsNot(first, ir._cell(2, 1, 7, 0, "obstacle_default"))
        ir.matrix[first["id"]]["target_references"].append("test origin")
        self.assertEqual(ir.matrix[second["id"]]["target_references"], [])

    def test_ragged_layout_closed_table_and_layer_scope_do_not_bleed(self):
        pcb, model, plan, _ = fixture()
        context = pcb.records[1].data["ruleContext"]
        table, = context["safeSpacing"]
        table["content"][12].pop()
        table["isOpen"] = False
        context["isForAll"] = "LAYER"
        ir = ShadowRuleIR(pcb, [pcb], model, plan, {})
        self.assertIsNot(ir.matrix_tables[2, 1].row_starts, ir.matrix_tables[3, 1].row_starts)
        cell = ir._cell(3, 1, 12, 11, "selected_matrix")
        self.assertEqual(ir.matrix[cell["id"]]["applicability"], {"open": False, "scope": "LAYER"})
        for layer, i, j in ((1, 12, 12), (7, 12, 11), (1, 2, -1)):
            with self.assertRaisesRegex(ValueError, "unknown SAFE matrix cell"):
                ir._cell(3, layer, i, j, "selected_matrix")

    def test_same_name_across_domains_keeps_members_polarity_scopes_and_fields(self):
        pcb, model, plan, _ = fixture()
        for line, name, positive in ((10, "X", True), (11, "N", False)):
            model.nets.append(NS(line=line, name=name, isPositiveNet=positive,
                                 differentialName="X", netType="X", equalLengthGroupName=None))
            pcb.records.append(Record("NET", ("NET", name), line, line, {}))
        for line, kind in ((12, "POUR"), (13, "REGION")):
            pcb.records.append(Record(kind, "X", line, line, {"layerId": line, "path": [line]}))
        for line, kind in enumerate(("NET", "DIFF_PAIR", "NET_CLASS", "POUR", "REGION"), 20):
            model.selectors.append(NS(target_type=kind, target="X", line=line))
            pcb.records.append(Record("RULE_SELECTOR", ("RULE_SELECTOR", (kind, "X")), line, line, {
                "ruleOrder": line, "ruleKeyValue": {"COPPER": "fine"}, "copperValue": {}, "innerPlaneValue": {},
            }))
        # Same mapping value in another assignment field must remain distinct.
        pcb.records[-1].data.update(ruleKeyValue={}, copperValue={"COPPER": "fine"})
        ir = ShadowRuleIR(pcb, [pcb], model, plan, {})
        typed = {kind: ir.groups[ir.group_by_key[kind, "X"]]
                 for kind in ("NET", "DIFF_PAIR", "NET_CLASS", "POUR", "REGION")}
        self.assertEqual(len({ir.group_by_key[k, "X"] for k in typed}), 5)
        self.assertEqual(typed["NET"]["member_names"], ("X",))
        self.assertEqual(typed["DIFF_PAIR"]["member_names"], ("X", "N"))
        self.assertEqual(typed["DIFF_PAIR"]["polarities"], {ir._anchor(10): True, ir._anchor(11): False})
        self.assertEqual(typed["REGION"]["scope_expression"]["path"], [13])
        self.assertEqual(typed["POUR"]["scope_expression"]["layerId"], 12)
        a, b, region = (ir.selectors[ir._anchor(line)] for line in (20, 21, 24))
        self.assertIs(a["assignment_values"], b["assignment_values"])
        self.assertIsNot(a["assignment_values"], region["assignment_values"])
        self.assertNotEqual(a["rule_order"], b["rule_order"])
        row = {"source_scope": "X", "type": "SAFE", "main_outline": {"source_region_selector_line": 24}}
        firstrun = ir._scope(row, ("const", True))
        secondrun = ir._scope(row, ("const", True))
        self.assertTrue(all(x is y for x, y in zip(firstrun, secondrun)))
        selectors = [edge for edge in firstrun if edge["input_kind"] == "selector"]
        self.assertEqual([("field" in e, e.get("field")) for e in selectors], [(False, None), (True, None)])

    def test_anchor_cache_still_rejects_a_different_line_with_the_same_effective_identity(self):
        pcb, model, plan, _ = fixture()
        pcb.records.append(Record("RULE", pcb.records[0].identifier, 99, 99, {}))
        ir = ShadowRuleIR(pcb, [pcb], model, plan, {})
        self.assertIs(ir._anchor(2), ir._anchor(2))
        with self.assertRaisesRegex(ValueError, "duplicate effective source"):
            ir._anchor(99)


if __name__ == "__main__":
    unittest.main()
