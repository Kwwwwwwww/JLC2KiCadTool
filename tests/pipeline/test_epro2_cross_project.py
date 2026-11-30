"""Guard and real-record tests for H direct-writer mappings."""
from dataclasses import replace
from types import SimpleNamespace
import unittest

from shapely import Point, Polygon
from shapely.ops import unary_union

from jlc2kicad_tool.conversion.pcb.epro2_artwork import artwork_rings, pcb_text
from jlc2kicad_tool.conversion.pcb.epro2_board import _footprint, _graphic, _pad, _standalone_pad
from jlc2kicad_tool.conversion.pcb.epro2_geometry import pcb_xy
from jlc2kicad_tool.conversion.pcb.epro2_mechanics import _outline_reference_proof, plane_parts
from jlc2kicad_tool.kicad.kicad_document import one, value
from jlc2kicad_tool.conversion.rules.epro2_direct_rules import direct_rule_set
from jlc2kicad_tool.source.epro2 import Document, Epro2Error, Record
from jlc2kicad_tool.source.epro2_design import Coverage
from jlc2kicad_tool.verify.epro2_readback import _roundtrip_geometry, _sexpr_values


def row(kind, data, ident="x", line=2):
    return Record(kind, ident, 1, line, data)


class PadAndOutlineTest(unittest.TestCase):
    def test_testpoint_paste_requires_unique_closed_rule(self):
        from jlc2kicad_tool.conversion.rules.epro2_model import Paste, Rule, RuleSet, closed_testpoint_paste

        rule = Rule("PASTE", "default", True, 1, Paste("mil", 0, 0, -1000, -1000))
        model = RuleSet([rule], [], [], [])
        self.assertTrue(closed_testpoint_paste(model))
        for unsafe in (replace(model, rules=[]), replace(model, rules=[rule, rule]),
                       replace(model, rules=[replace(rule, context=Paste("mil", 0, 0, -1000, 0))]),
                       replace(model, selectors=[SimpleNamespace(ruleKeyValue={"PASTE": "override"})]),
                       replace(model, diagnostics=[{"type": "RULE_SELECTOR"}])):
            self.assertFalse(closed_testpoint_paste(unsafe))

    def test_testpoint_paste_respects_layer_flip_and_explicit_overrides(self):
        data = dict(num="1", layerId=1, padType="TEST", centerX=0, centerY=0, padAngle=0,
                    defaultPad=dict(padType="ELLIPSE", width=20, height=20))
        for source_layer, local in ((1, "topPasteExpansion"), (2, "bottomPasteExpansion")):
            for back in (False, True):
                side = "B" if (source_layer == 2) != back else "F"
                for kind, margin, policy, paste in (
                        ("TEST", None, True, False), ("TEST", 0, True, True),
                        ("TEST", 2, True, True), ("NORMAL", None, True, True),
                        ("TEST", None, False, True)):
                    pad = _pad(row("PAD", {**data, "layerId": source_layer, "padType": kind, local: margin}),
                               pcb_xy, back, 0, "pad", "NET", close_test_paste=policy)
                    layers = one(pad, "layers")[1:]
                    self.assertEqual(layers, [side + ".Cu", *([side + ".Paste"] if paste else []), side + ".Mask"])
                    if margin is not None:
                        self.assertEqual(value(pad, "solder_paste_margin"), margin * .0254)

    def test_library_reference_visibility_requires_located_source_designator(self):
        canvas = row("CANVAS", {"originX": 2, "originY": 1})
        attrs = dict(key="Designator", valueVisible=True, layerId=71, x=12, y=21, angle=30)
        for fields, visible in (([], False), ([dict(attrs, valueVisible=False)], False),
                                ([attrs], True), ([dict(attrs, x=None)], False),
                                ([dict(attrs, layerId=99)], False), ([attrs, attrs], False)):
            doc = Document("FOOTPRINT", "example", 1, [canvas, *[row("ATTR", f) for f in fields]])
            evidence = Coverage(SimpleNamespace(diagnostics=[]))
            fp = _footprint(doc, "example", evidence, designator_layers={71: "User.8"})
            reference = one(fp, "property")
            self.assertEqual(one(one(reference, "effects"), "hide") is None, visible)
            if visible:
                self.assertEqual(value(reference, "layer"), "User.8")
                self.assertEqual(one(reference, "at")[1:], [.254, -.508, 30])
            if fields and fields[0].get("valueVisible") and not visible:
                self.assertTrue(evidence.diagnostics)

    def test_probe_standalone_plated_slot_keeps_local_drill_offset(self):
        slot = {"layerId": 12, "netName": "GND", "num": "2", "centerX": 1644.38, "centerY": 47.5,
                "padAngle": 0, "hole": {"holeType": "SLOT", "width": 39.37, "height": 19.686},
                "defaultPad": {"padType": "OVAL", "width": 78.74, "height": 27.559}, "specialPad": [],
                "padOffsetX": -.001, "padOffsetY": 0, "relativeAngle": 0, "plated": True,
                "padType": "NORMAL", "topSolderExpansion": 2, "bottomSolderExpansion": 2}
        _, fp, library = _standalone_pad(Document("PCB", "board", 1), row("PAD", slot), (10, 45), "GND")
        self.assertIn("board_only", [str(x) for x in one(fp, "attr")[1:]])
        pad = one(fp, "pad")
        self.assertEqual(value(pad, "net"), "GND")
        self.assertEqual(value(one(library, "pad"), "net"), "")
        self.assertEqual(one(pad, "at")[1:], [-.000025, 0, 0])
        self.assertEqual(_sexpr_values(one(pad, "drill")[1:]),
                         ["oval", .999998, .500024, ["offset", .000025, 0]])
        with self.assertRaisesRegex(Epro2Error, "nonorthogonal"):
            _pad(row("PAD", {**slot, "relativeAngle": 45}), pcb_xy, False, 0, "pad", "GND")

    def test_thermal_back_slot_and_bare_bottom_pad(self):
        pad = {"layerId": 12, "num": "4", "centerX": 205.71, "centerY": -36.025, "padAngle": 0,
               "hole": {"holeType": "SLOT", "width": 60.239, "height": 19.686},
               "defaultPad": {"padType": "OVAL", "width": 68, "height": 32}, "specialPad": [],
               "padOffsetX": -.002, "padOffsetY": .0025, "relativeAngle": 90, "plated": True, "padType": "NORMAL"}
        source = row("PAD", pad)
        target = _pad(source, lambda p: pcb_xy((p[0], -p[1])), True, 90, "pad", "GND")
        self.assertEqual(one(target, "at")[1:], [5.224983, -.914971, 90])
        self.assertEqual(_sexpr_values(one(target, "drill")[1:]),
                         ["oval", .500024, 1.530071, ["offset", .000051, -.000063]])
        smd = {**pad, "layerId": 2, "hole": None, "centerX": 510, "centerY": 70,
               "num": "50", "padOffsetX": 0, "padOffsetY": 0}
        _, fp, _ = _standalone_pad(Document("PCB", "board", 1), row("PAD", smd), (10, 45), "GND")
        self.assertEqual(one(one(fp, "pad"), "layers")[1:], ["B.Cu", "B.Paste", "B.Mask"])

    def test_board_slot_bom_exclusion_requires_explicit_source_flag(self):
        traces = Coverage(SimpleNamespace(diagnostics=[]))
        doc = Document("FOOTPRINT", "test", 1, [row("CANVAS", {"originX": 0, "originY": 0})])
        source = row("COMPONENT", {"layerId": 1, "x": 0, "y": 0, "angle": 0})
        for flag, excluded in (("no", True), ("yes", False), (None, False)):
            inst = SimpleNamespace(row=source, ref="P1", attrs={"Value": "Header"}, fields={})
            if flag is not None:
                inst.attrs["Add into BOM"] = flag
            graphic = _footprint(doc, "header", traces, inst=inst, nets=("pcb", {}, None))
            self.assertEqual("exclude_from_bom" in _sexpr_values(one(graphic, "attr")[1:]), excluded)

    def test_probe_footprint_outline_already_drawn_at_board_edge(self):
        canvas = row("CANVAS", {"originX": 0, "originY": 0})
        doc = Document("FOOTPRINT", "footprint", 1, [canvas])
        source = row("POLY", {"path": [102.364, -129.921, "L", 102.364, 129.921]})
        inst = SimpleNamespace(ref="sample", row=row("COMPONENT", {"x": 3834.641, "y": 177.195,
                                                                    "layerId": 1, "angle": 0}))
        outline = Polygon([(0, 0), (99.9998, 0), (99.9998, -35), (0, -35)])
        proof = _outline_reference_proof(doc, inst, source, outline, (0, 0))
        self.assertGreater(proof["boundary_overlap_mm"], 6)
        inst.row.data["x"] -= 5
        self.assertIsNone(_outline_reference_proof(doc, inst, source, outline, (0, 0)))
        inst.row.data["x"] += 10
        self.assertIsNone(_outline_reference_proof(doc, inst, source, outline, (0, 0)))

    def test_thermal_coincident_round_silkscreen_stroke_becomes_dot(self):
        source = row("POLY", {"path": [80, -64.995, "L", 80, -64.995], "width": 6})
        (shape,) = _graphic(source, pcb_xy, "fp", "F.SilkS", "graphic")
        self.assertEqual(str(shape[0]), "fp_circle")
        self.assertEqual(one(shape, "center")[1:], [2.032, 1.650873])
        with self.assertRaisesRegex(Epro2Error, "no geometry"):
            _graphic(source, pcb_xy, "fp", "F.Cu", "graphic")


class PlaneAndArtworkTest(unittest.TestCase):
    def test_thermal_rounded_plane_piece_and_separate_void(self):
        # This island repeats the exact deci-degree semicircle encoding in
        # e385. An independently synthetic reverse ring tests void retention.
        island = [54.7455, 1205.8953, "ARC", -1800, 61.8165, 1212.9663, "L", 94.0839, 1180.6989,
                  "ARC", -1800, 87.0129, 1173.6279, "L", 54.7455, 1205.8953]
        solid = [0, 0, "L", 0, 40, 40, 40, 40, 0, 0, 0]
        void = [10, 10, "L", 30, 10, 30, 30, 10, 30, 10, 10]
        fills = [{"id": "curve", "netName": "3V3", "width": 0, "path": [island]},
                 {"id": "void", "netName": "GND", "width": 0, "path": [solid, void]}]
        first, second = list(plane_parts(fills, pcb_xy))
        self.assertAlmostEqual(first[3]["source_area_mm2"], .34505, places=5)
        self.assertEqual(second[3]["voids"], 1)
        geometry = unary_union([Polygon(points) for points in second[2]])
        self.assertFalse(geometry.covers(Point(.508, -.508)))
        self.assertAlmostEqual(geometry.area, (40**2-20**2)*.0254**2)
        with self.assertRaisesRegex(Epro2Error, "deci-degree witness"):
            list(plane_parts(fills[1:], pcb_xy))
        fills[1]["path"][1] = [0, 0, "L", 41, 0, 41, 20, 0, 20, 0, 0]
        with self.assertRaisesRegex(Epro2Error, "winding"):
            list(plane_parts(fills, pcb_xy))

    def test_silkscreen_text_and_vector_reject_unverified_scopes(self):
        source = {"origin": "LEFT_BOTTOM", "angle": 90, "mirror": False, "x": 165, "y": 260, "text": "V",
                  "fontFamily": "default", "fontSize": 40, "strokeWidth": 6, "reverse": False}
        target = pcb_text(source, "B.SilkS", pcb_xy, "label")
        self.assertEqual(one(target, "at")[3], 270)
        self.assertEqual(one(one(one(target, "effects"), "font"), "size")[1:], [.7112, .6096])
        self.assertIn("mirror", _sexpr_values(one(one(target, "effects"), "justify")[1:]))
        with self.assertRaisesRegex(Epro2Error, "expansion"):
            pcb_text({**source, "expansion": 2}, "B.SilkS", pcb_xy, "label")
        image = {"angle": 0, "width": 10, "height": 5, "startX": 20, "startY": 30, "mirror": True,
                 "path": [[0, 0, "L", 10, 0, 10, 5, 0, 5, 0, 0], [2, 1, "L", 4, 1, 4, 2, 2, 2, 2, 1]]}
        artwork = unary_union([Polygon(ring) for ring in artwork_rings(image, "B.SilkS", pcb_xy)])
        self.assertAlmostEqual(artwork.area, 48*.0254**2)
        self.assertFalse(artwork.contains(Point(23*.0254, -26.5*.0254)))
        with self.assertRaisesRegex(Epro2Error, "layer or rotation"):
            artwork_rings(image, "F.Cu", pcb_xy)
        with self.assertRaisesRegex(Epro2Error, "layer or rotation"):
            artwork_rings({**image, "angle": 10}, "F.SilkS", pcb_xy)


class DirectRuleVariantsTest(unittest.TestCase):
    def test_probe_rule_unit_uses_routing_defaults_and_independent_vias(self):
        radius = row("RULE", {"ruleState": "DEFAULT", "ruleContext": {
            "unit": "mm", "minRadius": 12.0079, "defRadius": 12.0079, "maxRadius": 1968.9961,
            "minInner": 6.0039, "defInner": 6.0039, "maxInner": 1181.0039}}, ("RULE", "RADIUS", "Default"))
        matrix = [[7.0866]*(i+1 if i < 11 else i) for i in range(13)]
        spacing = row("RULE", {"ruleState": "DEFAULT", "ruleContext": {"unit": "mm", "isForAll": "ALL",
                      "safeSpacing": [{"layerId": 1, "isOpen": True, "content": matrix}]}},
                      ("RULE", "SAFE", "Default"))
        entries = [row("CANVAS", {"unit": "mm"}), row("PREFERENCE", {"lastViaDiameter": 24.016,
                   "lastViaInnerDiameter": 12.008}), radius, spacing]
        entries += [row("VIA", {"viaType": "NORMAL", "centerX": x, "centerY": 20,
                                "viaDiameter": 24.016, "holeDiameter": 12.008}, str(x), 6+x)
                    for x in (1, 2)]
        doc = Document("PCB", "board", 1, entries)
        model, changes = direct_rule_set(doc)
        self.assertEqual(len(model.rules), 2)
        self.assertEqual(len(changes), 3)
        self.assertEqual(spacing.data["ruleContext"]["unit"], "mm")
        model, _ = direct_rule_set(replace(doc, records=entries[:-1]))
        self.assertTrue(all("unsupported unit" in item["reason"] for item in model.diagnostics))
        matrix[0].append(1)
        model, _ = direct_rule_set(doc)
        self.assertEqual(len(model.rules), 1)
        self.assertIn("row length", model.diagnostics[0]["reason"])

    def test_roundtrip_nested_drill_comparison_preserves_numbers(self):
        written = [["offset", 0.0, .000127]]
        saved = [["offset", 0, .000127]]
        self.assertEqual(_sexpr_values(written), _sexpr_values(saved))
        self.assertNotEqual(_sexpr_values(written), _sexpr_values([["offset", 0, .000128]]))

    def test_native_reversed_arc_and_coincident_assembly_copy(self):
        arc = {"kind": "gr_arc", "geometry": {"start": [0, 0], "mid": [1, 1], "end": [2, 0]},
               "attributes": {"layer_set": ["Edge.Cuts"]}, "parent": None, "id": None}
        reversed_ = {**arc, "geometry": {"start": [2, 0], "mid": [1, 1.000010], "end": [0, 0]}}
        line = {"kind": "gr_line", "geometry": {"start": [0, 0], "end": [2, 0]},
                "attributes": {"layer_set": ["B.Fab"]}, "parent": None, "id": None}
        with_duplicate = {"arc": arc, "retained": line, "duplicate": line}
        result = _roundtrip_geometry(with_duplicate, {"arc": reversed_, "retained": {**line, "geometry": {"start": [0., 0], "end": [2., 0]}}})
        self.assertEqual(result["differences"], [])
        self.assertEqual({r["type"] for r in result["native_normalizations"]},
                         {"native_assembly_duplicate", "native_arc_reparameterized"})
        reversed_["geometry"]["mid"] = [1, 1.001]
        self.assertEqual(len(_roundtrip_geometry(with_duplicate, {"arc": reversed_})["differences"]), 3)
