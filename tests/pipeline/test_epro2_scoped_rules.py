"""Exercise independent V3 rule scopes and native copper filling."""
from pathlib import Path
from tempfile import TemporaryDirectory
from contextlib import nullcontext
from copy import deepcopy
from math import cos, pi, sin
from uuid import UUID
import json
import os
import unittest
from unittest.mock import patch

from sexpdata import loads
from shapely.geometry import Point, Polygon
from shapely.ops import unary_union

from jlc2kicad_tool.conversion.pcb.epro2_board import _zone
from jlc2kicad_tool.conversion.pcb.epro2_geometry import pcb_xy
from jlc2kicad_tool.kicad.kicad_document import nodes, one, read, set_value, value, write
from jlc2kicad_tool.verify.kicad_drc import KiCadRunner
from jlc2kicad_tool.conversion.rules.epro2_gui import render_graphical_rules
from jlc2kicad_tool.conversion.rules.epro2_edge_band import _convex_inset, apply_edge_bands, verify_edge_bands
from jlc2kicad_tool.conversion.rules.epro2_emit import render_rules
from jlc2kicad_tool.conversion.rules.epro2_map import FILL_GROUP, LINE_GROUP, PlannedRules
from jlc2kicad_tool.conversion.rules.epro2_model import (Copper, Net, PadConnection, PerLayer, Radius, Rule, RuleSet, Safe,
                                               SafeLayer, Selector, Track, TrackConnection, TrackWidths)
from jlc2kicad_tool.conversion.rules.epro2_outline_clearance import (OUTLINE_GROUP, outline_drc_minimum, outline_nominal_minimum,
                                                           unverified_drilled_pad_classes)
from jlc2kicad_tool.conversion.rules.epro2_scoped import SCOPED_EDITOR, apply_scoped_rules
from jlc2kicad_tool.source.epro2 import Document, Record


BOARD = '''(kicad_pcb (version 20260206) (generator "scope_probe")
  (general (thickness 1.6)) (paper "A4")
  (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
  (setup (pad_to_mask_clearance 0))
  (gr_rect (start 1 1) (end 48 30) (stroke (width 0.05) (type default))
    (fill no) (layer "Edge.Cuts") (uuid "19b7b9b4-0f14-473a-98c0-85074e5bb777"))
)'''
PROBE_ZONE = "0286c5f9-1f23-47bd-8887-e7bee4352780"


def scenario(*, has_region_geometry=True, edition=SCOPED_EDITOR, custom_copper=False, layered_copper=False,
             radius_selector=False, outline=False, outline_inside_region=False, outline_drill_limit=5,
             explicit_safe_inside_region=False, duplicate_case_pour=False,
             regional_cells=None, region_at_edge=False, curved_region=False, competing_copper_region=False):
    board = loads(BOARD)
    project = {"meta": {"filename": "project.kicad_pro", "version": 1},
               "board": {"design_settings": {"rules": {}}}}
    def record(line, kind, key, **fields):
        return Record(kind, key, line, line, fields)

    src_pour = record(30, "POUR", "pour", name="Plane", netName="REF", order=1, layerId=2,
                      path=[["R", 400, 650, 1200, 450, 0, 0]], keepIsland=True,
                      pourType={"pourType": "SOLID", "fineness": 5})
    offset = (0, 20)
    zone = _zone(src_pour, lambda point: pcb_xy(point, offset), "B.Cu", "REF", PROBE_ZONE)
    board.append(zone)
    if duplicate_case_pour:
        alias = deepcopy(zone)
        set_value(alias, "name", "PLANE")
        set_value(alias, "uuid", str(UUID(int=234)))
        board.append(alias)
    records = [src_pour, record(11, "LAYER", ("LAYER", 1), use=True, layerType="TOP"),
               record(12, "LAYER", ("LAYER", 2), use=True, layerType="BOTTOM")]
    if has_region_geometry:
        region = ["R", 750, 600, 200, 200, 0, 0]
        if outline_inside_region:
            region = ["R", 0, 850, 2000, 1300, 0, 0]
        elif explicit_safe_inside_region:
            region = ["R", 300, 750, 1400, 650, 0, 0]
        elif region_at_edge:
            region = ["R", 30, 708, 110, 280, 0, 0]
        elif curved_region:
            region = ["CIRCLE", 850, 500, 100]
        records.append(record(20, "REGION", "shield", regionType="CONSTRAINT", name="Source Shield", prohibitType=[],
                              layerId=12 if region_at_edge else 2,
                              path=[region]))
    if competing_copper_region:
        records.append(record(26, "REGION", "copper", regionType="CONSTRAINT", name="Source Copper", prohibitType=[],
                              layerId=12, path=[["R", 30, 680, 110, 32, 0, 0]]))
    doc = Document("PCB", "probe-board", 1, records)
    matrix = tuple(tuple(10 if 7 in (i, j) else outline_drill_limit if (i, j) == (12, 11) else 5
                         for j in range(i+1 if i < 11 else i)) for i in range(13))
    safe = Rule("SAFE", "Global", True, 1, Safe("mil", "ALL", (SafeLayer(1, True, matrix, ()),)))
    base = Rule("TRACK", "Default", True, 2, Track("mil", PerLayer(True, (TrackWidths(1, 4, 5, 50),))))
    named = Rule("TRACK", "Thick", False, 3, Track("mil", PerLayer(True, (TrackWidths(1, 8, 9, 50),))))
    single = (PadConnection(1, "DIRECT", 0, 0, 90),)
    if layered_copper:
        single += (PadConnection(2, "DIVERGENCE", 8, 10, 90),)
    copper = Rule("COPPER", "Fill", True, 4, Copper("mil", PerLayer(True, single),
                  PerLayer(True, (PadConnection(1, "DIVERGENCE", 10, 10, 90),)),
                  PerLayer(True, (TrackConnection(1, "DIRECT"),))))
    radius = Rule("RADIUS", "Through", True, 5, Radius("mil", 7, 7, 63, 4, 4, 63))
    rules = [safe, base, named, copper, radius]
    region_rule = "Still unresolved"
    if regional_cells is not None:
        region_rule = "Local"
        local = tuple(tuple(regional_cells.get((i, j), v) for j, v in enumerate(row))
                      for i, row in enumerate(matrix))
        rules.append(Rule("SAFE", region_rule, False, 25, Safe("mil", "ALL", (SafeLayer(1, True, local, ()),))))
    model = RuleSet(rules,
                    [Selector("REGION", "shield", 21, 2, {"SAFE": region_rule}, {}, {}),
                     Selector("NET_CLASS", "Power class", 22, 4, {"TRACK": "Thick"}, {}, {})],
                    [Net(n, 8, "Power class" if n=="POWER" else None, None, False, None, False, None)
                     for n in ("REF", "OUT", "POWER")], [])
    if custom_copper:
        model.selectors.append(Selector("POUR", "pour", 23, 2, {"COPPER": "Fill"}, {}, {}))
    if explicit_safe_inside_region:
        model.selectors.append(Selector("POUR", "pour", 23, 2, {"SAFE": "Global"}, {}, {}))
    if radius_selector:
        model.selectors.append(Selector("NET", "POWER", 24, 4, {"RADIUS": "Unresolved"}, {}, {}))
    if competing_copper_region:
        model.selectors.append(Selector("REGION", "copper", 27, 2, {"COPPER": "Fill"}, {}, {}))
    original = PlannedRules(pours=[dict(status="RESOLVED", target_index=0, target_uuid=PROBE_ZONE,
                            target_name="Plane", target_layer="B.Cu", layer_id=2, connection_line=4,
                            net="REF", source_id="pour", line=30)], errors=["regional SAFE unverified"],
                            via_size_comparison={"enabled": True, "editor_version": edition, "basis": "test",
                                                 "evidence_level": "SOURCE_SEMANTICS_VERIFIED"})
    members = []
    if outline:
        vertices = ((1, 1), (48, 1), (48, 30), (1, 30), (1, 1))
        for i, (start, end) in enumerate(zip(vertices, vertices[1:]), 100):
            key = str(UUID(int=i))
            board.append(loads(f'(gr_line (start {start[0]} {start[1]}) (end {end[0]} {end[1]})'
                               f' (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "{key}"))'))
            members.append(key)
    return board, project, apply_scoped_rules(original, doc, model, board, project, offset, edition, {},
                                              outline_members=members)


class ScopedRulesTest(unittest.TestCase):
    def test_large_inset_of_rounded_rectangle_keeps_its_four_straight_supports(self):
        core = Polygon([(3, 3), (77, 3), (77, 57), (3, 57)])
        outline = core.buffer(3, quad_segs=97)
        inset = _convex_inset(outline, 11.99896)
        expected = Polygon([(11.99896, 11.99896), (68.00104, 11.99896),
                            (68.00104, 48.00104), (11.99896, 48.00104)])
        self.assertLess(inset.boundary.hausdorff_distance(expected.boundary), 1e-10)
        self.assertTrue(_convex_inset(outline, 31).is_empty)

    def test_edge_band_shares_geometry_retains_other_limits_and_verifies_edits(self):
        board, settings, (plan, _, _, _) = scenario(outline=True, competing_copper_region=True,
                                                     regional_cells={(11, 0): 100, (11, 1): 100, (11, 5): 50})
        with patch("jlc2kicad_tool.conversion.rules.epro2_edge_band.project_clearance_nm", return_value=1270000) as resolve:
            report = apply_edge_bands(plan, board, settings, None, None)
        baseline = resolve.call_args.args[2]
        self.assertFalse(any(row.get("main_outline", {}).get("source_area") for row in baseline.rules))
        rewritten = [row for row in plan.rules if row.get("edge_band")]
        self.assertEqual([r["bounds"]["style"] for r in rewritten], ["track", "pad"])
        self.assertEqual({r["status"] for r in rewritten}, {"MAPPED_EQUIVALENT_FORM"})
        self.assertTrue(all("!A.intersectsArea('Source Copper')" in r["condition"] for r in rewritten))
        self.assertIn("content[11][0] = 100 mil", render_rules(plan))
        local_via, = [r for r in plan.rules if r.get("source_scope") == "shield" and r["cell"] == [11, 5]]
        self.assertEqual(local_via["constraint"], "edge_clearance")  # exactly T
        record, = report["bands"]
        self.assertEqual(record["layers"], ["B.Cu"])
        self.assertEqual(record["offset_nm"], 2540000)
        verify_edge_bands(board, report)
        for mutation in ("band", "outline", "scope", "layer", "keepout", "offset"):
            with self.subTest(mutation=mutation):
                altered, ledger = deepcopy(board), deepcopy(report)
                band, = [z for z in nodes(altered, "zone") if value(z, "name") == record["name"]]
                area, = [z for z in nodes(altered, "zone") if value(z, "name") == record["source_area"]]
                if mutation == "outline":
                    one(nodes(altered, "gr_line")[0], "start")[1] += .1
                elif mutation in ("band", "scope"):
                    shape = band if mutation == "band" else area
                    one(one(shape, "polygon"), "pts")[1][1] += .1
                elif mutation == "layer":
                    set_value(band, "layers", "F.Cu")
                elif mutation == "keepout":
                    set_value(one(band, "keepout"), "tracks", "not_allowed")
                else:
                    ledger["bands"][0]["offset_nm"] += 1000
                with self.assertRaises(ValueError):
                    verify_edge_bands(altered, ledger)

    def test_native_fallback_for_exterior_region_and_no_band_without_local_rules(self):
        board, settings, (plan, before, _, _) = scenario(outline=True, region_at_edge=True,
                                                          regional_cells={(11, 0): 100})
        with patch("jlc2kicad_tool.conversion.rules.epro2_edge_band.project_clearance_nm", return_value=1000000):
            report = apply_edge_bands(plan, board, settings, None, None)
        self.assertFalse(report["bands"])
        self.assertIn("exterior", report["retained_native"][0]["reason"])
        self.assertEqual(render_rules(plan), before)
        board, settings, (plan, _, _, _) = scenario(outline=True)
        with patch("jlc2kicad_tool.conversion.rules.epro2_edge_band.project_clearance_nm") as resolve:
            self.assertIsNone(apply_edge_bands(plan, board, settings, None, None))
            resolve.assert_not_called()

    def test_name_collision_or_unverified_object_class_preserves_native_rule(self):
        for cause in ("collision", "object"):
            with self.subTest(cause=cause):
                board, settings, (plan, before, _, _) = scenario(outline=True, regional_cells={(11, 0): 100})
                local, = [row for row in plan.rules if row.get("main_outline", {}).get("source_area")]
                if cause == "object":
                    local["cell"] = [11, 10]
                else:
                    duplicate = deepcopy(next(z for z in nodes(board, "zone") if value(z, "name") == "Source Shield"))
                    set_value(duplicate, "name", "jlc_edgeband_source shield_2.540000")
                    board.append(duplicate)
                with patch("jlc2kicad_tool.conversion.rules.epro2_edge_band.project_clearance_nm", return_value=1000000):
                    report = apply_edge_bands(plan, board, settings, None, None)
                self.assertFalse(report["bands"])
                self.assertEqual([r["rule"] for r in report["retained_native"]], [local["name"]])
                self.assertEqual(render_rules(plan), before)

    def test_outline_only_maps_selected_copper_using_nominal_source_limits(self):
        board, project, (plan, _, _, ledger) = scenario(outline=True)
        group, = [group for group in nodes(board, "group") if group[1] == OUTLINE_GROUP]
        self.assertEqual(one(group, "members")[1:], [str(UUID(int=i)) for i in range(100, 104)])
        self.assertNotIn("min_copper_edge_clearance", project["board"]["design_settings"]["rules"])
        selected = [r for r in plan.rules if r["constraint"] == "edge_clearance"]
        self.assertEqual([r["cell"] for r in selected], [[11, j] for j in (0, 1, 2, 3, 4, 5, 6, 9, 7)])
        self.assertTrue(all(OUTLINE_GROUP in r["condition"] for r in selected))
        self.assertIn("intersectsArea", selected[0]["condition"])
        self.assertIn("intersectsArea", selected[5]["condition"])
        self.assertEqual([float(r["bounds"]["min"]) for r in selected], [.127] * 8 + [.254])
        self.assertTrue(any(entry.get("cell") == [11, 10] for entry in ledger["blocked_scopes"]))

    def test_clearance_is_blocked_if_region_could_contain_outline(self):
        board, _, (plan, _, _, ledger) = scenario(outline=True, outline_inside_region=True)
        self.assertFalse(nodes(board, "group"))
        self.assertFalse(any(r["constraint"] == "edge_clearance" for r in plan.rules))
        self.assertTrue(any("contain the whole BOARD_OUTLINE" in b["reason"] for b in ledger["blocked_scopes"]))

    def test_stricter_drill_to_outline_blocks_only_via_copper_clearance(self):
        _, _, (plan, _, _, ledger) = scenario(outline=True, outline_drill_limit=8)
        applied = [r["cell"] for r in plan.rules if r["constraint"] == "edge_clearance"]
        self.assertEqual(applied, [[11, j] for j in (0, 1, 3, 6, 9, 7)])
        self.assertTrue(any(b.get("cell") == [11, 5] and "drill-to-outline" in b["reason"]
                            for b in ledger["blocked_scopes"]))

    def test_region_can_take_precedence_over_explicit_pour_safe_for_drc(self):
        _, _, (plan, _, _, ledger) = scenario(outline=True, explicit_safe_inside_region=True)
        self.assertEqual(plan.pours[0]["scoped_safe_status"], "WRITTEN")
        applied = [r["cell"] for r in plan.rules if r["constraint"] == "edge_clearance"]
        self.assertEqual(applied, [[11, j] for j in (*range(7), 9)])
        self.assertTrue(any(b.get("cell") == [11, 7] and "different or unresolved" in b["reason"]
                            for b in ledger["blocked_scopes"]))

    def test_case_colliding_pour_keeps_existing_edge_clearance(self):
        _, _, (plan, _, _, ledger) = scenario(outline=True, duplicate_case_pour=True)
        self.assertFalse(any(r["cell"] == [11, 7] for r in plan.rules if r["constraint"] == "edge_clearance"))
        self.assertTrue(any(b.get("cell") == [11, 7] and "case-insensitive" in b["reason"]
                            for b in ledger["blocked_scopes"]))

    def test_edge_threshold_preserves_binary64_source_rule_tie(self):
        for mil, cutoff, displayed in [(11.8, 300990, .30149), (10, 252730, .25323), (12, 303530, .30403)]:
            nm, native = outline_drc_minimum(mil)
            self.assertEqual(nm, cutoff)
            self.assertEqual(float(native), displayed)
        self.assertIsNone(outline_drc_minimum(0))
        self.assertEqual(float(outline_nominal_minimum(11.8)), .29972)
        self.assertIsNone(outline_nominal_minimum(0))

    def test_copper_only_region_can_compete_when_priority_is_unknown(self):
        _, _, (plan, _, _, _) = scenario(outline=True, region_at_edge=True, competing_copper_region=True,
                                         regional_cells={(11, 1): .1})
        local, = [r for r in plan.rules if r.get("source_scope") == "shield" and r["cell"] == [11, 1]]
        self.assertIn("enclosedByArea('Source Shield')", local["condition"])
        self.assertIn("!A.intersectsArea('Source Copper')", local["condition"])

    def test_regions_are_equivalent_per_object_and_keep_stricter_drills_guarded(self):
        _, _, (plan, _, _, _) = scenario(outline=True, regional_cells={(11, 1): .1, (12, 11): 10})
        rules = [r for r in plan.rules if r["constraint"] == "edge_clearance"]
        default = {r["cell"][1]: r for r in rules if not r["source_scope"]}
        for j in (0, 3, 6):
            self.assertEqual(default[j]["main_outline"]["equivalent_source_regions"], ["shield"])
            self.assertNotIn("intersectsArea", default[j]["condition"])
        for j in (1, 2, 4, 5):
            self.assertEqual(default[j]["main_outline"]["equivalent_source_regions"], [])
            self.assertIn("intersectsArea", default[j]["condition"])
        local, = [r for r in rules if r["source_scope"] == "shield"]
        self.assertEqual(local["source_mil"], .1)
        self.assertIn("enclosedByArea", local["condition"])

    def test_different_rule_in_curved_region_keeps_native_check(self):
        _, _, (plan, _, _, ledger) = scenario(outline=True, curved_region=True, regional_cells={(11, 1): .1})
        mapped = [r for r in plan.rules if r["constraint"] == "edge_clearance" and r["cell"] == [11, 1]]
        rule, = mapped
        self.assertIn("intersectsArea", rule["condition"])
        self.assertTrue(any(b.get("cell") == [11, 1] and b.get("source_id") == "shield"
                            for b in ledger["blocked_scopes"]))

    def test_drilled_pads_need_a_verified_enclosing_land(self):
        board = loads('''(kicad_pcb (footprint "fixture"
            (pad "1" thru_hole oval (size 1 2) (drill oval 0.6 1.4 (offset 0.1 0)))
            (pad "2" thru_hole oval (size 1 2) (drill oval 0.6 1.4 (offset 0.3 0))
                (property pad_prop_testpoint))))''')
        self.assertEqual(unverified_drilled_pad_classes(board), {4})

    @unittest.skipUnless(os.getenv("JLC_TEST_ORIGINAL_KICAD"), "original KiCad is opt-in")
    def test_main_outline_uses_regional_pad_membership_and_qualified_copper(self):
        board, project, (_, dru, _, _) = scenario(outline=True, region_at_edge=True,
                                                  regional_cells={(11, 1): .1}, competing_copper_region=True)
        board.remove(one(board, "gr_rect"))
        for index, (x, y, mode, shape, extra) in enumerate((
                (1.165, 4, "smd", "rect", ""),
                (1.21, 10, "smd", "rect", ""),
                (1.31, 11, "smd", "rect", ""),
                (1.24, 13, "smd", "rect", "(property pad_prop_testpoint)"),
                (1.21, 15, "thru_hole", "oval", "(drill oval 0.2 0.25)"),
                (1.31, 17, "thru_hole", "oval", "(drill oval 0.2 0.25)")), 1):
            layers = '"*.Cu" "*.Mask"' if mode == "thru_hole" else '"F.Cu" "F.Mask"'
            board.append(loads(f'''(footprint "pad{index}" (layer "F.Cu") (at {x} {y})
                (pad "1" {mode} {shape} (at 0 0) (size 0.3 0.3) {extra}
                     (layers {layers}) (net "REF") (uuid "{UUID(int=index)}")))'''))
        for index, (x, y) in enumerate(((1.1, 19), (1.2, 21), (1.2, 23)), 7):
            board.append(loads(f'''(gr_poly (pts (xy {x} {y}) (xy 1.8 {y})
                    (xy 1.8 {y+.3}) (xy {x} {y+.3}))
                (stroke (width 0) (type default)) (fill yes) (layer "F.Cu")
                (net "REF") (uuid "{UUID(int=index)}"))'''))
        board.append(loads(f'''(group "{FILL_GROUP}" (uuid "{UUID(int=96)}")
                              (members "{UUID(int=7)}" "{UUID(int=8)}"))'''))
        board.append(loads(f'''(gr_line (start 1.25 24) (end 1.25 25)
                (stroke (width 0.3) (type default)) (layer "F.Cu")
                (net "REF") (uuid "{UUID(int=10)}"))'''))
        board.append(loads(f'''(group "{LINE_GROUP}" (uuid "{UUID(int=97)}")
                              (members "{UUID(int=10)}"))'''))
        for index, y in ((11, 2.020), (12, 3.100)):
            board.append(loads(f'''(footprint "pad{index}" (layer "F.Cu") (at 1.165 {y})
                (pad "1" smd rect (at 0 0) (size 0.3 0.3)
                     (layers "F.Cu" "F.Mask") (net "REF") (uuid "{UUID(int=index)}")))'''))
        with TemporaryDirectory() as temp:
            root = Path(temp)
            write(root / "project.kicad_pcb", board)
            (root / "project.kicad_dru").write_text(dru, encoding="utf-8")
            (root / "project.kicad_pro").write_text(json.dumps(project), encoding="utf-8")
            runner = KiCadRunner(Path(os.environ["JLC_TEST_ORIGINAL_KICAD"]), root / "work")
            drc = runner.analyse_saved(root, "outline", parity=False, rpt=False)
            fails = {UUID(r["items"][1]["uuid"]).int: r["description"] for r in drc["violations"]
                     if r["type"] == "copper_edge_clearance"}
            self.assertEqual(set(fails), {2, 4, 5, 7, 9, 10, 11, 12}, fails)
            self.assertIn("SAFE Global", fails[2])
            self.assertIn("SAFE Global", fails[4])
            self.assertIn("SAFE Global", fails[5])
            self.assertIn("SAFE Global", fails[7])
            self.assertIn("0.5000", fails[9])
            self.assertIn("SAFE Global", fails[10])
            self.assertIn("0.5000", fails[11])
            self.assertIn("0.5000", fails[12])

    def test_existing_defaults_with_protected_region_and_independent_dimensions(self):
        _, project, (active, _, floors, ledger) = scenario()
        constraints = project["board"]["design_settings"]["rules"]
        self.assertEqual(constraints, {"min_track_width": .1016, "min_via_diameter": .35433})
        self.assertEqual(len(floors), 2)
        self.assertEqual(len(ledger["scope_areas"]), 1)
        self.assertEqual(active.pours[0]["local_clearance_after_mm"], 0)
        scoped = [r for r in active.rules if r["type"] == "SAFE"]
        self.assertTrue(scoped)
        self.assertTrue(all("intersectsArea" in r["condition"] for r in scoped))
        self.assertTrue(any("POWER" in r["condition"] for r in active.rules if r["source_rule"] == "Thick"))
        modes = {r["bounds"]["style"] for r in active.rules if r["constraint"] == "zone_connection"}
        self.assertEqual(modes, {"solid", "thermal_reliefs"})
        self.assertTrue(all(r["layer"] == "B.Cu" and "layerId=1" in r["field"]
                            for r in active.rules if r["constraint"] == "zone_connection"))

    def test_missing_region_geometry_blocks_safe_without_blocking_dimensions(self):
        _, _, (active, _, _, ledger) = scenario(has_region_geometry=False)
        self.assertFalse(any(r["type"] == "SAFE" for r in active.rules))
        self.assertTrue(any(r["constraint"] == "track_width" for r in active.rules))
        self.assertTrue(any(r["constraint"] == "via_diameter" for r in active.rules))
        self.assertFalse(any(r["constraint"] == "zone_connection" for r in active.rules))
        self.assertFalse(ledger["scope_areas"])

    def test_other_editor_retains_previous_atomic_gate(self):
        _, project, scoped = scenario(edition="unverified")
        self.assertIsNone(scoped)
        self.assertFalse(project["board"]["design_settings"]["rules"])

    def test_unresolved_radius_selector_retains_annular_floor(self):
        _, settings, (plan, _, _, _) = scenario(radius_selector=True)
        self.assertNotIn("min_via_annular_width", settings["board"]["design_settings"]["rules"])
        self.assertFalse(any(row["constraint"] == "annular_width" for row in plan.rules))

    @unittest.skipUnless(os.getenv("JLC_TEST_ORIGINAL_KICAD"), "original KiCad is opt-in")
    def test_independent_pth_and_normal_via_annulus_preserve_other_via_floors(self):
        _, project, (plan, dru, _, _) = scenario()
        board = loads(BOARD)
        one(board, "layers").extend([loads('(4 "In1.Cu" signal)'), loads('(6 "In2.Cu" signal)')])
        for index, (kind, last_layer) in enumerate((("", "B.Cu"), ("blind", "In1.Cu"), ("micro", "In1.Cu")), 1):
            board.append(loads(f'''(via {kind} (at {5*index} 10) (size 0.3556) (drill 0.2032)
                                   (layers "F.Cu" "{last_layer}") (net "REF") (uuid "{UUID(int=index)}"))'''))
        board.append(loads(f'''(footprint "Probe-PTH" (layer "F.Cu") (at 20 10) (attr through_hole)
                              (pad "1" thru_hole circle (at 0 0) (size 0.3556 0.3556) (drill 0.2032)
                                  (layers "*.Cu" "*.Mask") (net "REF") (uuid "{UUID(int=4)}")))'''))
        radius_rules = [r for r in plan.rules if r["type"] == "RADIUS"]
        gui_report = {"rules": [], "selectors": [], "pours": [], "board_constraints": []}
        gui, _ = render_graphical_rules(radius_rules, gui_report, [])
        edited = deepcopy(plan)
        for r in edited.rules:
            if r.get("source_pth_annulus"):
                r["bounds"]["min"] = "0.1"
        with TemporaryDirectory() as temp:
            root = Path(temp)
            for name, rules, expected in (("control", "(version 1)", {1, 2, 3, 4}),
                                          ("scoped", dru, {2, 3}), ("gui", gui, {2, 3}),
                                          ("edited PTH", render_rules(edited), {2, 3, 4})):
                with self.subTest(mode=name):
                    staged = root / name
                    staged.mkdir()
                    write(staged / "project.kicad_pcb", board)
                    (staged / "project.kicad_dru").write_text(rules, encoding="utf-8")
                    (staged / "project.kicad_pro").write_text(json.dumps(project), encoding="utf-8")
                    runner = KiCadRunner(Path(os.environ["JLC_TEST_ORIGINAL_KICAD"]), root / (name + "-work"))
                    drc = runner.analyse_saved(staged, "native", parity=False, rpt=False)
                    failing = {UUID(r["items"][0]["uuid"]).int for r in drc["violations"]
                               if r["type"] == "annular_width"}
                    self.assertEqual(expected, failing)

    def test_custom_copper_uses_reference_while_network_uses_layer_override(self):
        for custom, expected_mode, expected_row in ((True, "solid", 1), (False, "thermal_reliefs", 2)):
            with self.subTest(custom=custom):
                _, _, (plan, _, _, _) = scenario(custom_copper=custom, layered_copper=True)
                single, = [r for r in plan.rules
                           if r["constraint"] == "zone_connection" and r["field"].startswith("sglPad")]
                self.assertEqual(single["bounds"]["style"], expected_mode)
                self.assertIn(f"[layerId={expected_row}]", single["field"])

    @unittest.skipUnless(os.getenv("JLC_TEST_ORIGINAL_KICAD"), "original KiCad is opt-in")
    def test_native_refill_retains_smd_direct_and_pth_thermal_and_scopes_width(self):
        board, project, (_, dru, _, _) = scenario()
        for x, kind, extra in ((15, "smd", '(layers "B.Cu")'),
                               (31, "thru_hole", '(drill 0.5) (layers "*.Cu" "*.Mask")')):
            attribute = "smd" if kind == "smd" else "through_hole"
            board.append(loads(f'''(footprint "Probe-{kind}" (layer "{'B.Cu' if kind == 'smd' else 'F.Cu'}")
                (at {x} 9) (attr {attribute})
                (pad "1" {kind} circle (at 0 0) (size 1.5 1.5) {extra} (net "REF")))'''))
        board.extend(loads(f'(segment (start 35 {y}) (end 41 {y}) (width 0.15) (layer "B.Cu") (net "{net}"))')
                     for y, net in ((21, "POWER"), (23, "OUT")))
        for index, (x, y, net) in enumerate(((33, 18, "REF"), (33, 18.25, "OUT"),
                                             (20, 6.5, "REF"), (20, 6.75, "OUT")), 1):
            board.append(loads(f'''(segment (start {x} {y}) (end {x+2} {y}) (width 0.15)
                             (layer "B.Cu") (net "{net}") (uuid "{UUID(int=index)}"))'''))
        for index, (outer, hole) in enumerate(((.3556, .2032), (.35, .2)), 7):
            board.append(loads(f'''(via (at {42+index/2} 27) (size {outer}) (drill {hole}) (net "REF")
                             (layers "F.Cu" "B.Cu") (uuid "{UUID(int=index)}"))'''))
        output = os.getenv("JLC_TEST_SCOPED_PROBE_ROOT")
        if output:
            Path(output).mkdir()
        with (nullcontext(output) if output else TemporaryDirectory()) as temp:
            root = Path(temp)
            staged = root/"staged"
            staged.mkdir()
            write(staged/"project.kicad_pcb", board)
            (staged/"project.kicad_pro").write_text(json.dumps(project), encoding="utf8")
            (staged/"project.kicad_dru").write_text(dru, encoding="utf8")
            moved = staged.rename(root/"moved")
            runner = KiCadRunner(Path(os.environ["JLC_TEST_ORIGINAL_KICAD"]),root/"work")
            self.assertEqual(runner.run(["version"], moved, "version").stdout.strip(), "10.0.6")
            reopened = runner.analyse_saved(moved, "native", parity=False, rpt=False)
            width, = [r for r in reopened["violations"] if r["type"] == "track_width"]
            self.assertIn("EPRO2 TRACK Thick", width["description"])
            self.assertIn("POWER", width["items"][0]["description"])
            findings = {(r["type"], frozenset(item["uuid"] for item in r["items"])): r
                        for r in reopened["violations"]}
            outside_pair = ("clearance", frozenset(str(UUID(int=i)) for i in (1, 2)))
            inside_pair = ("clearance", frozenset(str(UUID(int=i)) for i in (3, 4)))
            self.assertIn("EPRO2 SAFE Global", findings[outside_pair]["description"])
            if inside_pair in findings:
                self.assertNotIn("EPRO2 SAFE", findings[inside_pair]["description"])
            for kind in ("via_diameter", "drill_out_of_range"):
                self.assertNotIn((kind, frozenset([str(UUID(int=7))])), findings)
                self.assertIn("EPRO2 RADIUS Through", findings[kind, frozenset([str(UUID(int=8))])]["description"])
            tree = read(moved/"project.kicad_pcb")
            zone, = [z for z in nodes(tree,"zone") if str(value(z,"uuid")) == PROBE_ZONE]
            polygon_models = [Polygon([pt[1:3] for pt in one(poly,"pts")[1:]]).buffer(0)
                              for poly in nodes(zone,"filled_polygon")]
            fill = unary_union(polygon_models)
            def arc_samples(x):
                return sum(fill.covers(Point(x+.9*cos(i*pi/16), 9+.9*sin(i*pi/16))) for i in range(32))
            direct, thermal = arc_samples(15), arc_samples(31)
            self.assertEqual(direct, 32)
            self.assertGreater(thermal, 0)
            self.assertLess(thermal, direct)
