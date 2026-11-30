from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as N
import json
import os
import unittest

from sexpdata import loads
from jlc2kicad_tool.kicad.kicad_document import nodes, one, value, read, write
from jlc2kicad_tool.verify.kicad_drc import KiCadRunner
from jlc2kicad_tool.conversion.rules.epro2_emit import render_rules
from jlc2kicad_tool.conversion.rules.epro2_map import PlannedRules
from jlc2kicad_tool.conversion.rules.epro2_mask_artwork import (
    EDITOR, SCOPE, artwork_members, apply_mask_artwork, group_inventory, verify_artwork_groups,
    restore_circle_aperture, CIRCLE_STROKE_MM)
from jlc2kicad_tool.source.epro2 import Epro2Error
from jlc2kicad_tool.source.epro2_design import expr, uid


def fixture():
    board = loads('''(kicad_pcb (version 20260206) (generator pcbnew) (general (thickness 1.6))
      (paper "A4") (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (1 "F.Mask" user)
      (3 "B.Mask" user) (25 "Edge.Cuts" user)) (setup (pad_to_mask_clearance 0.0508))
      (gr_rect (start 0 0) (end 30 30) (stroke (width 0.05) (type default))
      (fill none) (layer "Edge.Cuts")))''')
    for index, (kind, layer) in enumerate((("gr_circle", "F.Mask"), ("fp_circle", "B.Mask"))):
        key = uid("mask-test", index)
        shape = loads(f'''({kind} (center 10 10) (end 11 10) (stroke (width 0) (type default))
          (fill solid) (layer "{layer}") (uuid "{key}"))''')
        group = expr("group", SCOPE, expr("uuid", uid(key, "group")), expr("members", key))
        if kind.startswith("gr_"):
            board.extend((shape, group))
        else:
            board.append(expr("footprint", "test", expr("layer", "F.Cu"), expr("at", 0, 0),
                              expr("uuid", uid("mask-test", "fp")), shape, group))
    model = N(rules=[N(kind="SOLDER", default=True, name="Default", line=1)])
    return board, model


class MaskArtworkTest(unittest.TestCase):
    def test_circle_outline_is_source_bounded_and_does_not_change_other_geometry(self):
        for variant in ("valid", "existing-source-stroke", "width", "missing-width", "mixed-path", "target-stroke",
                        "not-admitted", "polygon", "wrong-radius", "angled-radius", "already-expanded"):
            with self.subTest(variant=variant):
                board, _ = fixture(); shape = deepcopy(nodes(board, "gr_circle")[0])
                one(shape,"end")[1:]=[13.048,10]
                issues=[]; records=[]
                evidence=N(issue=lambda *a, **k: issues.append((a,k)), record=lambda *a, **k: records.append((a,k)))
                row=N(kind="FILL",data={"path":[["CIRCLE",0,0,120]],"width":.2})
                members=[value(shape,"uuid")]
                if variant=="existing-source-stroke": one(one(shape,"stroke"),"width")[1]=CIRCLE_STROKE_MM
                if variant=="width": row.data["width"]=1
                if variant=="missing-width": del row.data["width"]
                if variant=="mixed-path": row.data["path"].append(["CIRCLE",1,1,1])
                if variant=="target-stroke": one(one(shape,"stroke"),"width")[1]=.05
                if variant=="not-admitted": members=[]
                if variant=="polygon": shape[0]=loads("gr_poly")
                if variant=="wrong-radius": one(shape,"end")[1]=14
                if variant=="angled-radius": one(shape,"end")[2]=10.1
                if variant=="already-expanded": one(shape,"end")[1]=13.05054
                before=deepcopy(shape)
                restore_circle_aperture(None,row,[shape],members,evidence)
                if variant in ("valid","existing-source-stroke"):
                    self.assertEqual(value(one(shape,"stroke"),"width"),0)
                    one(one(before,"stroke"),"width")[1]=0
                    one(before,"end")[1]=13.05054
                    self.assertEqual(shape,before);self.assertEqual(len(records),1);self.assertFalse(issues)
                else:
                    self.assertEqual(shape,before);self.assertFalse(records)
                    self.assertEqual(bool(issues),variant not in ("not-admitted","polygon"))

    def test_admission_requires_proved_source_fields(self):
        board, _ = fixture()
        shape = nodes(board, "gr_circle")[0]
        source = {"layerId": 5, "fillStyle": "SOLID", "netName": "", "isBridgingCopper": False,
                  "path": [["CIRCLE", 0, 0, 120]], "refs": [], "networkList": []}
        for variant in ("valid", "editor", "missing-net", "net", "missing-bridge", "bridge", "style", "type", "layer", "path",
                        "missing-refs", "pad-ref", "missing-network-list", "network-list"):
            with self.subTest(variant=variant):
                data = deepcopy(source); shapes = [deepcopy(shape)]; issues = []
                evidence = N(snapshot=N(project={"editorVersion": EDITOR}),
                             issue=lambda *a, **k: issues.append((a, k)))
                row = N(kind="FILL", data=data)
                if variant == "editor": evidence.snapshot.project["editorVersion"] = "unknown"
                if variant == "missing-net": del data["netName"]
                if variant == "net": data["netName"] = "N"
                if variant == "missing-bridge": del data["isBridgingCopper"]
                if variant == "bridge": data["isBridgingCopper"] = True
                if variant == "style": data["fillStyle"] = "GRID"
                if variant == "type": row.kind = "POLY"
                if variant == "layer": one(shapes[0], "layer")[1] = "F.Cu"
                if variant == "path": del data["path"]
                if variant == "missing-refs": del data["refs"]
                if variant == "pad-ref": data["refs"] = ["pad"]
                if variant == "missing-network-list": del data["networkList"]
                if variant == "network-list": data["networkList"] = ["N"]
                members = artwork_members(None, row, shapes, evidence)
                self.assertEqual(bool(members), variant == "valid")
                self.assertEqual(bool(issues), variant != "valid")

    def test_rule_keeps_geometry_and_pad_expansion(self):
        board, model = fixture(); before = deepcopy(board); plan = PlannedRules()
        library = deepcopy(nodes(board, "footprint")[0])
        report = apply_mask_artwork(plan, board, {"test": library}, model)
        self.assertTrue(report["applied"])
        self.assertEqual(board, before)
        self.assertEqual(value(one(board, "setup"), "pad_to_mask_clearance"), .0508)
        self.assertEqual(plan.rules[0]["bounds"], {"opt": "0"})
        self.assertIn("A.Type == 'Graphic'", plan.rules[0]["condition"])
        self.assertEqual(len(report["groups"]), 2)
        verify_artwork_groups(board, report)
        verify_artwork_groups(library, {"schema": 1, "applied": True, "groups": report["libraries"]["test"]})

    def test_ambiguous_scope_and_precedence_leave_plan_untouched(self):
        for variant in ("duplicate", "missing", "wrong-layer", "cross-owner", "competing", "same-name", "existing-rule", "no-default"):
            with self.subTest(variant=variant):
                board, model = fixture(); plan = PlannedRules()
                group = nodes(board, "group")[0]; key = one(group, "members")[1]
                if variant == "duplicate": one(group, "members").append(key)
                if variant == "missing": one(group, "members")[1] = uid("missing")
                if variant == "wrong-layer": one(nodes(board, "gr_circle")[0], "layer")[1] = "F.Cu"
                if variant == "cross-owner":
                    shape = nodes(board, "gr_circle")[0]; board.remove(shape); nodes(board, "footprint")[0].append(shape)
                if variant == "competing": board.append(expr("group", "other", expr("uuid", uid("other")), expr("members", key)))
                if variant == "same-name": board.append(deepcopy(group))
                if variant == "existing-rule": plan.rules.append({"constraint": "solder_mask_expansion"})
                if variant == "no-default": model.rules.clear()
                before = deepcopy(board); before_plan = deepcopy(plan)
                report = apply_mask_artwork(plan, board, {}, model)
                self.assertFalse(report["applied"]); self.assertTrue(report["blocked"])
                self.assertEqual(plan, before_plan); self.assertEqual(board, before)

    def test_readback_rejects_removed_or_transferred_scope(self):
        board, model = fixture(); report = apply_mask_artwork(PlannedRules(), board, {}, model)
        for variant in ("removed", "changed-layer", "transferred", "schema"):
            b = deepcopy(board); r = deepcopy(report)
            if variant == "removed": b.remove(nodes(b, "group")[0])
            if variant == "changed-layer": one(nodes(b, "gr_circle")[0], "layer")[1] = "B.Mask"
            if variant == "transferred":
                g = nodes(b, "group")[0]; b.remove(g); nodes(b, "footprint")[0].append(g)
            if variant == "schema": r["schema"] = 2
            with self.subTest(variant=variant), self.assertRaises(Epro2Error): verify_artwork_groups(b, r)

    @unittest.skipUnless(os.getenv("JLC_TEST_ORIGINAL_KICAD"), "stock KiCad is opt-in")
    def test_native_restored_circle_matches_manufacturing_diameter(self):
        from gerbonara import GerberFile, MM
        with TemporaryDirectory() as temp:
            root=Path(temp);project=root/"project";project.mkdir()
            board,model=fixture();plan=PlannedRules();proofs=[]
            evidence=N(issue=lambda *a,**k: self.fail(str((a,k))),record=lambda *a,**k: proofs.append(k))
            row=N(kind="FILL",data={"path":[["CIRCLE",0,0,120]],"width":.2})
            for owner,kind in ((board,"gr_circle"),(nodes(board,"footprint")[0],"fp_circle")):
                circle=nodes(owner,kind)[0];one(circle,"end")[1:]=[13.048,10]
                restore_circle_aperture(None,row,[circle],[value(circle,"uuid")],evidence)
            self.assertEqual(len(proofs),2)
            report=apply_mask_artwork(plan,board,{},model)
            write(project/"project.kicad_pcb",board)
            (project/"project.kicad_pro").write_text('{}',encoding="utf8")
            (project/"project.kicad_dru").write_text(render_rules(plan),encoding="utf8")
            runner=KiCadRunner(Path(os.environ["JLC_TEST_ORIGINAL_KICAD"]),root/"work")
            runner.analyse_saved(project,"circle",parity=False,rpt=False)
            saved=read(project/"project.kicad_pcb");verify_artwork_groups(saved,report)
            for owner,kind in ((saved,"gr_circle"),(nodes(saved,"footprint")[0],"fp_circle")):
                circle=nodes(owner,kind)[0]
                self.assertEqual(value(one(circle,"stroke"),"width"),0)
                self.assertAlmostEqual(one(circle,"end")[1]-one(circle,"center")[1],3.05054,places=6)
            plots=root/"plots";plots.mkdir()
            runner.run(["pcb","export","gerbers","--layers","F.Mask,B.Mask","-o",str(plots)+"/","project.kicad_pcb"],project,"circle-gerbers")
            count=0
            for file in plots.iterdir():
                if file.suffix.lower() not in (".gts",".gbs",".gbr"):continue
                boxes=[obj.bounding_box(unit=MM) for obj in GerberFile.open(file).objects]
                self.assertTrue(boxes)
                width=max(bb[1][0] for bb in boxes)-min(bb[0][0] for bb in boxes)
                height=max(bb[1][1] for bb in boxes)-min(bb[0][1] for bb in boxes)
                self.assertAlmostEqual(width,6.10108,places=6);self.assertAlmostEqual(height,6.10108,places=6)
                count+=1
            self.assertEqual(count,2)

    @unittest.skipUnless(os.getenv("JLC_TEST_ORIGINAL_KICAD"), "stock KiCad is opt-in")
    def test_native_rule_scope_survives_save_reopen_and_library_upgrade(self):
        with TemporaryDirectory() as temp:
            root = Path(temp); project = root / "project"; project.mkdir()
            board, model = fixture(); plan = PlannedRules()
            fp = nodes(board, "footprint")[0]
            # Both sides: a single literal opening over net A, with net B just
            # outside the source aperture but inside inherited pad expansion.
            for layer in ("F.Cu", "B.Cu"):
                board.append(expr("segment", expr("start", 9.8, 10), expr("end", 10.2, 10),
                                  expr("width", .1), expr("layer", layer), expr("net", "A"), expr("uuid", uid("A", layer))))
                board.append(expr("segment", expr("start", 11.04, 9.8), expr("end", 11.04, 10.2),
                                  expr("width", .02), expr("layer", layer), expr("net", "B"), expr("uuid", uid("B", layer))))
            report = apply_mask_artwork(plan, board, {"test": fp}, model)
            self.assertTrue(report["applied"])
            write(project / "project.kicad_pcb", board)
            (project / "project.kicad_pro").write_text('{}', encoding="utf8")
            library = project / "test.pretty"; library.mkdir()
            library_fp = deepcopy(fp)
            library_fp.extend((expr("version", 20260206), expr("generator", "pcbnew")))
            write(library / "test.kicad_mod", library_fp)
            runner = KiCadRunner(Path(os.environ["JLC_TEST_ORIGINAL_KICAD"]), root / "work")
            for label, margin, expected in (("literal", "0", 0), ("expanded", "0.0508", 2)):
                plan.rules[0]["bounds"]["opt"] = margin
                (project / "project.kicad_dru").write_text(render_rules(plan), encoding="utf8")
                runner.analyse_saved(project, label, parity=False, rpt=False)
                for stage in ("refill-save", "reopened"):
                    raw = json.loads((runner.reports / f"{label}-{stage}.json").read_bytes())
                    self.assertFalse([v for v in raw["violations"] if v["type"] == "rule_error"])
                    self.assertEqual(sum(v["type"] == "solder_mask_bridge" for v in raw["violations"]), expected)
                verify_artwork_groups(read(project / "project.kicad_pcb"), report)
            target = root / "upgraded.pretty"
            runner.run(["fp", "upgrade", "--force", "-o", str(target), str(library)], project, "library")
            verify_artwork_groups(read(target / "test.kicad_mod"),
                                  {"schema": 1, "applied": True, "groups": report["libraries"]["test"]})


if __name__ == "__main__":
    unittest.main()
