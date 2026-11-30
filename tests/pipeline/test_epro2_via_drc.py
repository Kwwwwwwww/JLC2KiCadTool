"""Probe EPRO2 through-via min/max at KiCad's stored precision."""
from decimal import Decimal, ROUND_HALF_UP
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from uuid import UUID

from jlc2kicad_tool.kicad.kicad_document import read, write
from jlc2kicad_tool.verify.kicad_drc import KiCadRunner
from jlc2kicad_tool.conversion.rules.epro2_direct_rules import direct_via_comparison
from jlc2kicad_tool.conversion.rules.epro2_emit import apply_plan
from jlc2kicad_tool.conversion.rules.epro2_map import _via_check_window, plan_rules
from jlc2kicad_tool.conversion.rules.epro2_model import parse_rule_set
from jlc2kicad_tool.source.epro2 import Document, Record
from jlc2kicad_tool.source.epro2_design import expr

SOURCE_PROBE = {
    "unit": "mil", "minRadius": 12.0079, "defRadius": 12.0079, "maxRadius": 1968.9961,
    "minInner": 6.0039, "defInner": 6.0039, "maxInner": 1181.0039,
}
CHECKS = {"via_diameter", "drill_out_of_range", "microvia_drill_out_of_range"}
BOARD = '''(kicad_pcb (version 20260206) (generator "precision_probe")
  (general (thickness 1.6)) (paper "A4")
  (layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
  (setup (pad_to_mask_clearance 0))
  (gr_rect (start 10 10) (end 250 250) (stroke (width 0.05) (type default))
    (fill no) (layer "Edge.Cuts") (uuid "9945204a-2031-4d08-8b76-bf0518496994"))
)'''


def _model():
    # The default RADIUS limits are from both real probe snapshots. NET-specific
    # scopes are purpose-built controls, independent of the tested project's names.
    matrix = [[0] * (i + 1 if i < 11 else i) for i in range(13)]
    widths = {"isOpen": True, "content": [{"layerId": 1, "stroMin": 5, "stroDef": 8, "stroMax": 100}]}
    saved_rules = [
        ("SAFE", "General", {"unit": "mil", "isForAll": "ALL",
                             "safeSpacing": [{"layerId": 1, "isOpen": True, "content": matrix, "columnNames": []}]}),
        ("TRACK", "Standard", {"unit": "mil", "track": widths}),
        ("DIFFER_ENTAIL", "Standard", {"unit": "mil", "stroWidth": widths, "spacing": {
            "isOpen": True, "content": [{"layerId": 1, "spacMin": 6, "spacDef": 6}]}, "differPairLenTolerMax": 10}),
        ("RADIUS", "Default", SOURCE_PROBE),
        ("RADIUS", "Larger", {**SOURCE_PROBE, "minRadius": 12.55, "defRadius": 12.55}),
        ("RADIUS", "Smaller", {**SOURCE_PROBE, "minRadius": 11.75}),
    ]
    records = [Record("LAYER", ("LAYER", 1), 1, 1, {"layerType": "TOP", "use": True})]
    for i, (name, title, data) in enumerate(saved_rules, 2):
        state = "NORMAL" if title in ("Larger", "Smaller") else "DEFAULT"
        records.append(Record("RULE", ("RULE", name, title), i, i, {"ruleState": state, "ruleContext": data}))
    for i, (net, rule) in enumerate((("Ordinary", None), ("LargerNet", "Larger"), ("SmallerNet", "Smaller")), 15):
        records.append(Record("NET", ("NET", net), i, i, {
            "netType": 0, "specialColor": None, "retLine": False, "differentialName": None,
            "isPositiveNet": False, "equalLengthGroupName": None}))
        if rule:
            records.append(Record("RULE_SELECTOR", ("RULE_SELECTOR", ("NET", net)), i+6, i+6,
                                  {"ruleOrder": 4, "ruleKeyValue": {"RADIUS": rule}, "copperValue": {},
                                   "innerPlaneValue": {}}))
    document = Document("PCB", "rule-fixture", 1, records)
    return document, parse_rule_set(document)


def _nm(mils):
    return int((Decimal(mils) * 25400).to_integral_value(rounding=ROUND_HALF_UP))


class RadiusMappingTest(unittest.TestCase):
    def test_lattice_bounds_keep_lower_half_step_only(self):
        self.assertEqual(_via_check_window(12.0079, 1968.9961), {
            "step_nm": 2540, "rule_buckets": [240, 39380], "min_nm": 608330, "max_nm": 100026469})
        self.assertEqual(_via_check_window(6.0039, 1181.0039)["max_nm"], 59996069)
        self.assertEqual(_via_check_window(11.975, 12.025)["rule_buckets"], [240, 241])
        # DAC source limits use different buckets.
        self.assertEqual(_via_check_window(9.8425, 196.8504)["min_nm"], 499110)
        self.assertIsNone(_via_check_window(-1, 15))
        self.assertIsNone(_via_check_window(20, 10))
        self.assertIsNone(_via_check_window(10, 50000))

    def test_unverified_version_and_explicit_via_overrides_retain_exact_mapping(self):
        doc, model = _model()
        known = direct_via_comparison(doc, "3.2.149.88089769")
        self.assertEqual(known["evidence_level"], "SOURCE_SEMANTICS_VERIFIED")
        self.assertEqual(direct_via_comparison(doc, "4.1.100")["evidence_level"], "SEMANTICS_INFERRED")
        self.assertFalse(direct_via_comparison(doc, "unknown")["enabled"])
        doc.records.append(Record("VIA", "v", 100, 100, {"viaType": "NORMAL", "ruleName": "own"}))
        blocked = direct_via_comparison(doc, "3.2.149.88089769")
        self.assertFalse(blocked["enabled"])
        self.assertEqual(blocked["source_lines"], [100])
        doc.records[-1] = Record("VIA", "v", 100, 100, {"viaType": "BLIND", "ruleName": ""})
        self.assertFalse(direct_via_comparison(doc, "3.2.149.88089769")["enabled"])

    def test_default_legacy_bounds_and_selected_direct_bounds(self):
        from sexpdata import loads
        doc, model = _model()
        board = loads(BOARD)
        legacy = plan_rules(doc, model, [], board)
        direct = plan_rules(doc, model, [], board, direct_zones={},
                            via_size_comparison=direct_via_comparison(doc, "3.2.149.88089769"))
        self.assertFalse(direct.errors, direct.errors)
        before, = [r for r in legacy.rules if r["name"] == "EPRO2 RADIUS Default outer"]
        after, = [r for r in direct.rules if r["name"] == before["name"]]
        self.assertEqual(before["bounds"]["min"], "0.610001")
        self.assertEqual(after["bounds"]["min"], "0.608330")
        self.assertEqual(after["bounds"]["opt"], before["bounds"]["opt"])
        self.assertEqual(before["condition"], "(A.Type == 'Via')")
        self.assertIn("A.Via_Type == 'Through'", after["condition"])
        self.assertEqual([r["name"] for r in direct.rules if r["type"] == "RADIUS" and
                          r["constraint"] == "via_diameter" and "through_via_comparison" in r],
                         ["EPRO2 RADIUS Default outer", "EPRO2 RADIUS Larger outer NET LargerNet",
                          "EPRO2 RADIUS Smaller outer NET SmallerNet"])
        project = {}
        _, floors, _ = apply_plan(direct, doc, model, board, project)
        rules = project["board"]["design_settings"]["rules"]
        self.assertEqual(rules["min_through_hole_diameter"], 0)
        self.assertEqual(rules["min_via_diameter"], .59563)
        self.assertEqual(project["net_settings"]["classes"][0]["via_diameter"], .610001)
        self.assertEqual(project["net_settings"]["classes"][0]["via_drill"], .304998)

    def test_sub_nm_bucket_ambiguity_preserves_only_affected_exact_checks(self):
        from sexpdata import loads
        doc, model = _model()
        doc.records.extend([
            Record("VIA", "left", 101, 101, {"viaType": "NORMAL", "ruleName": "",
                                            "viaDiameter": 23.94999, "holeDiameter": 12.0}),
            Record("VIA", "tie", 102, 102, {"viaType": "NORMAL", "ruleName": "",
                                           "viaDiameter": 23.95, "holeDiameter": 12.0}),
        ])
        projection = direct_via_comparison(doc, "3.2.149.88089769")
        conflict, = projection["unrepresentable_dimensions"]["via_diameter"]
        self.assertEqual((conflict["id"], conflict["stored_mm"], conflict["source_bucket"], conflict["stored_bucket"]),
                         ("left", .60833, 239, 240))
        board = loads(BOARD)
        plan = plan_rules(doc, model, [], board, direct_zones={}, via_size_comparison=projection)
        outer, = [item for item in plan.rules if item["name"] == "EPRO2 RADIUS Default outer"]
        inner, = [item for item in plan.rules if item["name"] == "EPRO2 RADIUS Default inner"]
        self.assertEqual(outer["bounds"]["min"], "0.610001")
        self.assertEqual(inner["bounds"]["min"], "0.303530")
        self.assertTrue(any(row["status"]=="BLOCKED" and row.get("source_vias") for row in plan.coverage))
        state = {}
        apply_plan(plan, doc, model, board, state)
        self.assertEqual(state["board"]["design_settings"]["rules"]["min_via_diameter"], .610001)

    @unittest.skipUnless(os.environ.get("JLC_TEST_ORIGINAL_KICAD"), "original KiCad integration is opt-in")
    def test_original_kicad_via_boundaries(self):
        from sexpdata import loads
        test_root = os.environ.get("JLC_TEST_VIA_PROBE_ROOT")
        if test_root:
            root = Path(test_root).resolve()
            root.mkdir()
        else:
            temp = TemporaryDirectory()
            self.addCleanup(temp.cleanup)
            root = Path(temp.name)
        cli = Path(os.environ["JLC_TEST_ORIGINAL_KICAD"]).resolve()
        doc, model = _model()
        board = loads(BOARD)
        state = {"meta": {"filename": "project.kicad_pro", "version": 1}}
        plan = plan_rules(doc, model, [], board, direct_zones={},
                          via_size_comparison=direct_via_comparison(doc, "3.2.149.88089769"))
        dru, _, _ = apply_plan(plan, doc, model, board, state)
        (root / "rule-plan.json").write_text(json.dumps(plan.rules, indent=2), encoding="utf-8")
        # Single variable at every boundary. Raw reports keep all violations.
        cases = [
            ("outer_23_949", _nm("23.949"), 304800, "Ordinary", "", {"via_diameter"}),
            ("outer_23_951", _nm("23.951"), 304800, "Ordinary", "", set()),
            ("outer_1nm_below", 608329, 304800, "Ordinary", "", {"via_diameter"}),
            ("outer_exact_half", 608330, 304800, "Ordinary", "", set()),
            ("outer_max_last_nm", 100026469, 304800, "Ordinary", "", set()),
            ("outer_max_half", 100026470, 304800, "Ordinary", "", {"via_diameter"}),
            ("hole_11_949", 609600, _nm("11.949"), "Ordinary", "", {"drill_out_of_range"}),
            ("hole_11_951", 609600, _nm("11.951"), "Ordinary", "", set()),
            ("hole_1nm_below", 609600, 303529, "Ordinary", "", {"drill_out_of_range"}),
            ("hole_exact_half", 609600, 303530, "Ordinary", "", set()),
            ("hole_max_last_nm", 90000000, 59996069, "Ordinary", "", set()),
            ("hole_max_half", 90000000, 59996070, "Ordinary", "", {"drill_out_of_range"}),
            ("regular_via", 609600, 304800, "Ordinary", "", set()),
            ("strict_net_via", 609600, 304800, "LargerNet", "", {"via_diameter"}),
            ("lenient_net_via", 600000, 304800, "SmallerNet", "", set()),
            ("default_rejects_lenient_size", 600000, 304800, "Ordinary", "", {"via_diameter"}),
            ("blind_keeps_exact_radius_check", 609600, 304800, "Ordinary", "blind", CHECKS - {"microvia_drill_out_of_range"}),
            ("non_via_plated_pad", 700000, 250000, "LargerNet", "pad", set()),
        ]
        results = []
        runner = KiCadRunner(cli, root / "commands-evidence")
        self.assertEqual(runner.run(["version"], root, "version").stdout.strip(), "10.0.6")
        for i, (case, outer, drill, net, kind, expected) in enumerate(cases, 1):
            with self.subTest(case=case):
                p = root / case
                p.mkdir()
                doc = loads(BOARD)
                identity = str(UUID(int=i))
                if kind == "pad":
                    obj = loads(f'''(footprint "TestPad" (layer "F.Cu") (at 120 120) (attr through_hole)
                        (pad "1" thru_hole circle (at 0 0) (size 0.7 0.7) (drill 0.25)
                          (layers "*.Cu" "*.Mask") (net "{net}") (uuid "{identity}")))''')
                else:
                    end = "In1.Cu" if kind else "B.Cu"
                    obj = loads(f'''(via {kind} (at 120 120) (size {outer / 1e6:.6f}) (drill {drill / 1e6:.6f})
                        (layers "F.Cu" "{end}") (net "{net}") (uuid "{identity}"))''')
                doc.append(obj)
                write(p / "project.kicad_pcb", doc)
                (p / "project.kicad_dru").write_text(dru, encoding="utf-8")
                (p / "project.kicad_pro").write_text(json.dumps(state), encoding="utf-8")
                args = ["pcb", "drc", "--severity-all", "--all-track-errors", "--format", "json",
                        "-o", str(p / "drc.json"), "project.kicad_pcb"]
                runner.run(args, p, case)
                raw = json.loads((p / "drc.json").read_text("utf-8"))
                findings = [v for v in raw["violations"] if v["type"] in CHECKS]
                actual = {v["type"] for v in findings}
                results.append({"case": case, "diameter_nm": outer, "drill_nm": drill, "via_type": kind or "through",
                                "net": net, "expected": sorted(expected), "detected": sorted(actual),
                                "findings": findings, "raw_report": str(p / "drc.json")})
                self.assertEqual(actual, expected)
                self.assertTrue(all(v["severity"] == "error" and v["items"][0]["uuid"] == identity
                                    for v in findings))
                if case == "strict_net_via":
                    self.assertIn("Larger outer NET LargerNet", findings[0]["description"])
                if kind == "blind":
                    self.assertTrue(all("other via types" in v["description"] for v in findings))
        (root / "boundary-results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2),
                                                    encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
