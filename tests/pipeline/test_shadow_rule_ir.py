from contextlib import redirect_stderr
from copy import deepcopy
from io import StringIO
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from jlc2kicad_tool.cli import main
from jlc2kicad_tool.conversion.rules.epro2_emit import render_rules
from jlc2kicad_tool.conversion.rules.epro2_map import PlannedRules, _matrix
from jlc2kicad_tool.conversion.rules.matrix_ir import compile_matrices
from jlc2kicad_tool.audit.shadow_ir import ShadowRuleIR, coverage_from_ir
from jlc2kicad_tool.source.epro2 import Document, Record


def fixture():
    pcb = Document("PCB", "pcb-uuid", 1)
    matrices = []
    for line, name, value in ((2, "default", 10), (3, "pour", 4)):
        content = [[value] * (i + 1) for i in range(13)]
        state = "DEFAULT" if line == 2 else "NORMAL"
        table = {"layerId": 1, "content": content, "isOpen": True}
        pcb.records.append(Record("RULE", ("RULE", "SAFE", name), line, line, {
            "ruleState": state, "ruleContext": {"unit": "mil", "isForAll": "ALL", "safeSpacing": [table]},
        }))
        matrices.append((NS(kind="SAFE", name=name, line=line), NS(**table)))
    model = NS(rules=[r for r, _ in matrices], nets=[], selectors=[])
    plan = PlannedRules()
    return pcb, model, plan, matrices


def make_report(pcb, model, plan):
    ir = ShadowRuleIR(pcb, [pcb], model, plan, {})
    for row in plan.rules:
        ir.record_block(row["name"], [row])
    return ir.report(render_rules(plan), "input hash", "snapshot.epru")


class ShadowRuleIRTest(unittest.TestCase):
    def test_maximum_retains_both_raw_cells(self):
        pcb, model, plan, matrices = fixture()
        pour, _ = matrices[1]
        row = plan.emit(pour, "safeSpacing[layerId=1].content[7][0]", 10, "test pour", "clearance", {"min": 0.254})
        row["clearance_resolution"] = {"obstacle_rule_line": 2, "obstacle_layer_id": 1}
        report = make_report(pcb, model, plan)
        clause, = report["constraints"].values()
        decision, = clause["origins"][0]["derivation_steps"]
        self.assertEqual(decision["operator"], "max")
        self.assertEqual(decision["result"], 10)
        self.assertEqual({report["matrix_cells"][key]["source_value"] for key in decision["inputs"]}, {4, 10})
        self.assertEqual(coverage_from_ir(report)["status"], "IMPLEMENTATION_VERIFIED")

    def test_regional_override_discards_inherited_maximum_and_checks_invalid_maximum(self):
        pcb, model, plan, matrices = fixture()
        pour, _ = matrices[1]
        row = plan.emit(pour, "safeSpacing[layerId=1].content[7][0]", 4, "test regional", "clearance", {"min": 0.1016})
        row["clearance_resolution"] = {"obstacle_rule_line": 2, "obstacle_layer_id": 1}
        with self.assertRaisesRegex(ValueError, "maximum differs"):
            make_report(pcb, model, plan)
        row["source_pour_pad_region"] = {"refill_selection": "regional_override"}
        clause, = make_report(pcb, model, plan)["constraints"].values()
        self.assertEqual(clause["derivation_method"], ["regional_matrix_override"])
        self.assertEqual([e["value"] for e in clause["source_inputs"] if e["input_kind"] == "matrix_cell"], [4])

    def test_live_merge_preserves_each_cell_and_has_no_rendering_effect(self):
        pcb, model, plan, matrices = fixture()
        rule, table = matrices[0]
        _matrix(plan, rule, table, None, relation="objects", pours=(), all_pours=())
        plan.rules = [r for r in plan.rules if r["constraint"] == "clearance"][:3]
        baseline = deepcopy(plan)
        compile_matrices(baseline)
        ir = ShadowRuleIR(pcb, [pcb], model, plan, {})
        compile_matrices(plan, shadow=ir)
        self.assertEqual(render_rules(plan), render_rules(baseline))
        merged, = plan.rules
        ir.record_block(merged["name"], [merged])
        report = ir.report(render_rules(plan), "input hash", "snapshot.epru")
        clause, = report["constraints"].values()
        self.assertEqual(sum(e["input_kind"] == "matrix_cell" for e in clause["source_inputs"]), 3)

    def test_target_identity_ignores_registration_name_and_file_order(self):
        pcb, model, plan, matrices = fixture()
        rule, _ = matrices[0]
        for i, typ in enumerate(("clearance", "hole_clearance")):
            plan.emit(rule, f"safeSpacing[layerId=1].content[7][{i}]", 10, typ, typ, {"min": 0.254})
        original = make_report(pcb, model, plan)
        edited = deepcopy(plan)
        edited.rules.reverse()
        for row in edited.rules:
            row["name"] = "renamed " + row["constraint"]
        new = make_report(pcb, model, edited)
        self.assertEqual(original["target_rules"].keys(), new["target_rules"].keys())
        for ident in original["target_rules"]:
            self.assertNotEqual(original["target_rules"][ident]["target_file_order"],
                                new["target_rules"][ident]["target_file_order"])

    def test_split_carries_source_into_both_blocks(self):
        pcb, model, plan, matrices = fixture()
        rule, _ = matrices[0]
        row = plan.emit(rule, "safeSpacing[layerId=1].content[7][0]", 10, "combined", "clearance",
                        {"min": 0.254, "opt": 0.254})
        ir = ShadowRuleIR(pcb, [pcb], model, plan, {})
        ir.record_block("before", [row])
        ir.finish_layout([("before", "recommendation", "opt"), ("before", "lower bound", "range")])
        text = ('(version 1)\n(rule "recommendation"\n  (constraint clearance (opt 0.254mm))\n)\n'
                '(rule "lower bound"\n  (constraint clearance (min 0.254mm))\n)\n')
        report = ir.report(text, "input hash", "snapshot.epru")
        self.assertEqual(len(report["target_rules"]), 2)
        clauses = list(report["constraints"].values())
        self.assertEqual(clauses[0]["source_inputs"], clauses[1]["source_inputs"])
        self.assertEqual(coverage_from_ir(report)["status"], "IMPLEMENTATION_VERIFIED")

    def test_missing_record_dangling_edge_wrong_scope_and_opaque_condition(self):
        pcb, model, plan, matrices = fixture()
        unknown = NS(kind="SAFE", name="unknown", line=99)
        plan.emit(unknown, "unknown", 1, "opaque", "clearance", {"min": 1}, "A.X ? 1 : 0")
        report = make_report(pcb, model, plan)
        rule, = report["target_rules"].values()
        self.assertEqual(rule["condition_status"], "UNVERIFIED")
        clause, = report["constraints"].values()
        clause["source_inputs"].append({"id": "missing", "input_kind": "source_rule", "role": "definition"})
        next(iter(report["source_rules"].values()))["source_document_uuid"] = "another-pcb"
        result = coverage_from_ir(report)
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual({d["code"] for d in result["diagnostics"]},
                         {"missing_source_record", "missing_value_source", "dangling_reference", "invalid_rule_scope"})

    def test_duplicate_render_handle_rejected(self):
        pcb, model, plan, _ = fixture()
        ir = ShadowRuleIR(pcb, [pcb], model, plan, {})
        ir.record_block("a", [])
        with self.assertRaisesRegex(ValueError, "duplicate DRU emission handle"):
            ir.record_block("a", [])

    def test_cli_passes_opt_in_and_rejects_schematic_only(self):
        with patch("jlc2kicad_tool.pipeline.epro2_direct.convert_direct", return_value=0) as convert:
            self.assertEqual(main(["convert", "board.epro2", "-o", "new", "--shadow-rule-ir"]), 0)
            self.assertTrue(convert.call_args.kwargs["shadow_rule_ir"])
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            main(["convert", "board.epro2", "-o", "new", "--shadow-rule-ir", "--schematic-only"])
