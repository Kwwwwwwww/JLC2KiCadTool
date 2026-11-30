"""Verified TRACK comparison, including limits that fall between stored coordinates."""
from dataclasses import replace
import unittest

from sexpdata import loads

from jlc2kicad_tool.conversion.rules.epro2_map import PlannedRules, size_check_bucket, size_check_window
from jlc2kicad_tool.conversion.rules.epro2_model import Net, PerLayer, Rule, RuleSet, Selector, Track, TrackWidths
from jlc2kicad_tool.conversion.rules.epro2_scoped import SCOPED_EDITOR
from jlc2kicad_tool.conversion.rules.epro2_track_width import apply_track_width_comparison
from jlc2kicad_tool.source.epro2 import Document, Record


class OrdinaryTrackComparatorTests(unittest.TestCase):
    def setUp(self):
        self.pcb = loads('(kicad_pcb (layers (0 "F.Cu" signal) (2 "B.Cu" signal)))')
        self.doc = Document("PCB", "fixture", 1, [
            Record("LAYER", ("LAYER", i), i, i, {"use": True, "layerType": kind})
            for i, kind in ((1, "TOP"), (2, "BOTTOM"))])
        self.plan = PlannedRules()
        self.nets = [Net(n, 9, "Supply" if n in ("PWR", "OVR") else None, None, False,
                         "PAIR" if n == "DP" else None, False, None) for n in ("SIG", "PWR", "OVR", "DP")]
        default = Track("mil", PerLayer(True, (TrackWidths(1, 6, 8, 100),)))
        thick = Track("mil", PerLayer(True, (TrackWidths(1, 3.5, 15, 100), TrackWidths(2, 7, 11, 50))))
        self.model = RuleSet([Rule("TRACK", "Default", True, 3, default), Rule("TRACK", "Thick", False, 4, thick)],
                             [Selector("NET_CLASS", "Supply", 5, 4, {"TRACK": "Thick"}, {}, {}),
                              Selector("NET", "OVR", 6, 4, {"TRACK": "default"}, {}, {})], self.nets, [])

    def apply(self, version=SCOPED_EDITOR, renames=None):
        return apply_track_width_comparison(self.plan, self.doc, self.model, self.pcb, renames or {}, version)

    def test_inclusive_nm_limits_and_source_ties(self):
        self.assertEqual(size_check_window(3.5, 100), {
            "step_nm": 2540, "rule_buckets": [35, 1000], "min_nm": 87630, "max_nm": 2541269})
        self.assertEqual([size_check_bucket(x) for x in (3.4499, 3.45, 3.4999, 100.0499, 100.05)],
                         [34, 35, 35, 1000, 1001])

    def test_positive_net_and_layer_membership_leaves_difference_rules_and_nominals_intact(self):
        diff = {"constraint": "track_width", "bounds": {"min": "0.1111"}}
        self.plan.rules.append(diff.copy())
        report = self.apply(renames={"PWR": "Rail"})
        self.assertEqual(self.plan.rules[0], diff)
        self.assertFalse(report["blocked"])
        rules = {r["layer"]: r for r in self.plan.rules[1:]}
        self.assertEqual(set(rules), {None, "F.Cu", "B.Cu"})
        self.assertEqual(rules[None]["ordinary_track_comparison"]["target_nets"], ("OVR", "SIG"))
        self.assertEqual(rules["F.Cu"]["ordinary_track_comparison"]["target_nets"], ("Rail",))
        self.assertEqual(rules["F.Cu"]["bounds"], {"min": "0.087630", "opt": "0.381000", "max": "2.541269"})
        self.assertEqual(rules["B.Cu"]["source_value"]["stroMin"], 7)
        self.assertNotIn("DP", " ".join(r["condition"] for r in rules.values()))

    def test_grid_collision_preserves_fallback_for_affected_net_layer_only(self):
        for line, width, kind in ((11, 3.449999, "LINE"), (12, 3.450001, "ARC")):
            self.doc.records.append(Record(kind, f"e{line}", line, line,
                                           {"layerId": 1, "width": width, "netName": "PWR"}))
        report = self.apply()
        issue, = report["blocked"]
        self.assertEqual((issue["source_id"], issue["source_line"], issue["net"], issue["layer"],
                          issue["kicad_width_nm"], issue["source_accepts"], issue["target_would_accept"]),
                         ("e11", 11, "PWR", "F.Cu", 87630, False, True))
        self.assertEqual([r["layer"] for r in self.plan.rules if r["source_rule"] == "Thick"], ["B.Cu"])
        self.assertTrue(any(r["source_rule"] == "Default" for r in self.plan.rules))

    def test_interior_bucket_change_does_not_block_the_rule(self):
        self.doc.records.append(Record("LINE", "interior", 22, 22,
                                       {"layerId": 1, "width": 4.449999, "netName": "PWR"}))
        self.assertFalse(self.apply()["blocked"])

    def test_undeclared_line_not_admitted_and_component_graphics_do_not_select_track_rules(self):
        self.doc.records.extend([
            Record("LINE", "unknown", 25, 25, {"layerId": 1, "netName": "Other", "width": 3.449999}),
            Record("FILL", "PWR", 26, 26, {"layerId": 1, "netName": "PWR", "ruleName": "Graphic rule"}),
            Record("COMPONENT", "SIG", 27, 27, {"layerId": 1, "name": "SIG", "width": 3.449999}),
        ])
        report = self.apply()
        issue, = report["blocked"]
        self.assertEqual((issue["source_id"], issue["source_line"], issue["net"]), ("unknown", 25, "Other"))
        for rule in self.plan.rules:
            self.assertNotIn("Other", rule["ordinary_track_comparison"]["target_nets"])
            self.assertIn("A.Type == 'Track'", rule["condition"])
            self.assertIn("A.Width > 0mm", rule["condition"])

    def test_unknown_version_or_regional_override_preserves_nominal_rules(self):
        self.assertIsNone(self.apply(version="unverified"))
        self.model.selectors.append(Selector("REGION", "box", 23, 2, {"TRACK": "Thick"}, {}, {}))
        self.assertEqual(self.apply()["blocked"][0]["selector_line"], 23)
        self.assertFalse(self.plan.rules)

    def test_unverified_wildcard_and_alias_collision_never_expand_scope(self):
        self.model.nets.extend([replace(self.nets[0], name="WILD?"), replace(self.nets[0], name="Collision")])
        report = self.apply(renames={"Collision": "PWR"})
        self.assertEqual({r["net"] for r in report["blocked"]}, {"PWR", "Collision", "WILD?"})
        self.assertEqual(self.plan.rules[0]["ordinary_track_comparison"]["target_nets"], ("OVR", "SIG"))

    def test_optimum_at_unrepresentable_upper_edge_is_diagnosed(self):
        self.model.rules[0] = replace(self.model.rules[0], context=Track(
            "mil", PerLayer(True, (TrackWidths(1, 3, 3.449999, 3.449999),))))
        report = self.apply()
        self.assertTrue(any("nominal routing width" in r["reason"] for r in report["blocked"]))
        self.assertFalse(any(r["source_rule"] == "Default" for r in self.plan.rules))
