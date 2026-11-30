"""Regression probes for the electrical, geometric and model readback verdicts."""
from copy import deepcopy
from types import SimpleNamespace
import unittest

import sexpdata

from jlc2kicad_tool.kicad.kicad_document import nodes, one
from jlc2kicad_tool.conversion.models3d import bind_step
from jlc2kicad_tool.verify.epro2_readback import _board_inventory, _roundtrip_geometry, source_partition


class ReadbackVerdictTests(unittest.TestCase):
    def setUp(self):
        self.board = sexpdata.loads("""(kicad_pcb (footprint "lib:fp" (uuid "fp")
            (pad "1" smd custom (uuid "pad") (size 1 1) (options (clearance outline) (anchor circle))
            (primitives (gr_poly (pts (xy 0 0) (xy 2 0) (xy 1 1)) (width 0) (fill yes)))
            (solder_mask_margin 0.1) (solder_paste_margin -0.05))))""")

    def audit(self, mutate):
        after = deepcopy(self.board)
        pad = nodes(nodes(after, "footprint")[0], "pad")[0]
        mutate(pad)
        return _roundtrip_geometry(_board_inventory(self.board), _board_inventory(after))

    @staticmethod
    def points(pad):
        return one(one(one(pad, "primitives"), "gr_poly"), "pts")

    def test_pad_vertex_and_manufacturing_attributes_are_observable(self):
        for change in (lambda p: self.points(p)[1].__setitem__(1, 0.5),
                       lambda p: one(one(p, "options"), "anchor").__setitem__(1, "rect"),
                       lambda p: one(p, "solder_mask_margin").__setitem__(1, 0.2),
                       lambda p: one(p, "solder_paste_margin").__setitem__(1, 0.0),
                       lambda p: p.append(sexpdata.loads("(roundrect_rratio 0.2)"))):
            with self.subTest(change=change):
                self.assertEqual([r["uuid"] for r in self.audit(change)["differences"]], ["pad"])

    def test_closed_polygon_rotation_and_winding_are_reported_as_equivalent(self):
        def rotate(pad):
            pts = self.points(pad)
            pts[1:] = [pts[2], pts[1], pts[3]]
        result = self.audit(rotate)
        self.assertFalse(result["differences"])
        self.assertEqual(result["native_normalizations"][0]["uuid"], "pad")

    def test_rewiring_polygon_edges_cannot_normalize(self):
        pad = nodes(nodes(self.board, "footprint")[0], "pad")[0]
        points = self.points(pad)
        points[1:] = [sexpdata.loads(s) for s in ("(xy 0 0)", "(xy 2 0)", "(xy 2 1)", "(xy 0 1)")]
        def cross(pad):
            pts = self.points(pad)
            pts[2], pts[3] = pts[3], pts[2]
        self.assertEqual(self.audit(cross)["differences"][0]["uuid"], "pad")

    def test_net_conflict_and_explicit_rename_fail_with_pin_evidence(self):
        pins = [dict(ref="U1", pin="1", source_group="g", target_net="N1")]
        key = ("U1", "1")
        result = source_partition(pins, {key: [dict(net="N1", net_index=1), dict(net="N2", net_index=2)]})
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(result["conflicting_readback_pins"][0]["pin"], key)
        result = source_partition(pins, {key: [dict(net="WRONG", net_index=1)]})
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(result["named_net_differences"][0]["expected"], "N1")

    def test_shared_anonymous_pin_participates_in_connectivity(self):
        pin = dict(ref="U1", pin="1", source_group="same", target_net=None)
        pins = [pin, pin.copy(), dict(pin, ref="U2")]
        endpoints = {(ref, "1"): [dict(net="auto-1", net_index=1)] for ref in ("U1", "U2")}
        self.assertEqual(source_partition(pins, endpoints)["status"], "PASSED")
        endpoints["U2", "1"] = [dict(net="auto-2", net_index=2)]
        result = source_partition(pins, endpoints)
        self.assertEqual(result["status"], "FAILED")
        self.assertTrue(result["changed_connectivity"])

    def test_declared_missing_model_and_rejected_model_are_separate(self):
        components = [SimpleNamespace(key=ref, ref=ref, raw={"attributes": attrs}) for ref, attrs in
                      (("A", {"3D Model": "m"}), ("B", {"3D Model": "m"}),
                       ("C", {}), ("D", {"3D Model": "m"}))]
        alignment = {c.key: c.key.lower() for c in components}
        report = {"bindings": [{"source_id": "A"}], "models": [{}],
                  "diagnostics": [{"code": "MODEL_NOT_BOUND", "source_id": "D"}]}
        bind_step.complete_report(report, components, alignment, 4, 2)
        self.assertEqual(report["status"], "PARTIAL")
        self.assertEqual({r["reference"]: r["reason"] for r in report["unbound"]},
                         {"B": "NO_VERIFIED_STEP_MODEL", "C": "NO_MODEL_IN_SOURCE", "D": "MODEL_REJECTED"})
        self.assertEqual(report["summary"]["missing_declared_models"], 1)
        self.assertEqual(report["summary"]["rejected_components"], 1)
        report["diagnostics"].clear()
        bind_step.complete_report(report, [components[0], components[2]], alignment, 2, 1)
        self.assertEqual(report["status"], "COMPLETE")
        self.assertEqual(report["summary"]["no_model_in_source"], 1)
