"""Exercise ordinary EPRO2 line-width boundaries through the writer and stock PCB DRC."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from jlc2kicad_tool.kicad.kicad_document import nodes, read, value
from jlc2kicad_tool.pipeline.epro2_direct import write_design
from jlc2kicad_tool.verify.kicad_drc import KiCadRunner
from jlc2kicad_tool.source.epro2 import Document, Record, Snapshot
from jlc2kicad_tool.source.epro2_design import Design, uid


def width_fixture(cases):
    # A minimal PCB with a resolved TRACK, while unrelated rule families remain absent.
    pcb = Document("PCB", "width-fixture", 1)
    sch = Document("SCH", "sch", 1, [Record("META", "meta", 1, 1, {"title": "Widths"})])
    board = Document("BOARD", "board", 1)

    def add(kind, identifier, **data):
        pcb.records.append(Record(kind, identifier, 1, len(pcb.records) + 2, data))

    add("CANVAS", "canvas", originX=0, originY=0)
    add("LAYER", ("LAYER", 1), use=True, layerType="TOP")
    add("LAYER", ("LAYER", 2), use=True, layerType="BOTTOM")
    add("LAYER_PHYS", "physical", thickness=63)
    add("POLY", "outline", polyType="BOARD_OUTLINE", layerId=11, width=2,
        path=[[0, 0, "L", 3000, 0, 3000, 3000, 0, 3000, 0, 0]])
    add("NET", ("NET", "Known"), netType=None, specialColor=None, retLine=False,
        differentialName=None, isPositiveNet=False, equalLengthGroupName=None)
    layers = [{"layerId": 1, "stroMin": 3.5, "stroDef": 7, "stroMax": 100},
              {"layerId": 2, "stroMin": 5, "stroDef": 8, "stroMax": 70}]
    add("RULE", ("RULE", "TRACK", "Ordinary"), ruleState="DEFAULT",
        ruleContext={"unit": "mil", "track": {"isOpen": True, "content": layers}})
    for i, (kind, net, layer, width, _) in enumerate(cases):
        fields = {"arcType": "DOT", "angle": 90} if kind == "ARC" else {}
        add(kind, f"trace-{i}", netName=net, layerId=layer, width=width, startX=200, startY=110 + i * 190,
            endX=600, endY=110 + i * 190, **fields)
    docs = [board, pcb, sch]
    snapshot = Snapshot(Path("rounded-width.epro2"), "fixture", "snapshot.epru",
                        {"editorVersion": "3.2.149.88089769"}, docs, [])
    return Design(snapshot, board, pcb, sch, (), {doc.uuid: doc for doc in docs})


@unittest.skipUnless(os.getenv("JLC_TEST_ORIGINAL_KICAD"), "original KiCad is opt-in")
class NativeTrackWidthTest(unittest.TestCase):
    def test_source_limits_on_native_lines_and_arcs(self):
        # The expected last column is independent of the converter's rule calculations.
        cases = [
            ("LINE", "Known", 1, 3.4499, True),
            ("LINE", "Known", 1, 3.45, False),
            ("LINE", "Known", 1, 3.4999, False),
            ("ARC",  "Known", 1, 100.0499, False),
            ("ARC",  "Known", 1, 100.05, True),
            ("ARC",  "Known", 2, 4.9499, True),
            ("ARC",  "Known", 2, 4.95, False),
            ("LINE", "Known", 2, 70.0499, False),
            ("LINE", "Known", 2, 70.05, True),
        ]
        design = width_fixture(cases)
        expected_bad = {uid(design.pcb.uuid, kind, f"trace-{i}")
                        for i, (kind, _, _, _, bad) in enumerate(cases) if bad}
        original_widths = {uid(design.pcb.uuid, kind, f"trace-{i}"): round(width * .0254, 6)
                           for i, (kind, _, _, width, _) in enumerate(cases)}

        with TemporaryDirectory() as temp:
            root = Path(temp)
            staged = root / "project"
            staged.mkdir()
            write_design(design, staged)
            settings = json.loads((staged / "project.kicad_pro").read_text(encoding="utf-8"))
            self.assertEqual(settings["board"]["design_settings"]["rules"]["min_track_width"], .0889)
            moved = staged.rename(root / "relocated")
            runner = KiCadRunner(Path(os.environ["JLC_TEST_ORIGINAL_KICAD"]), root / "verify")
            self.assertEqual(runner.run(["version"], moved, "version").stdout.strip(), "10.0.6")
            runner.analyse_saved(moved, "native", parity=False, rpt=False)
            board = read(moved / "project.kicad_pcb")
            self.assertEqual({str(value(item, "uuid")): float(value(item, "width"))
                              for kind in ("segment", "arc") for item in nodes(board, kind)}, original_widths)
            for stage in ("refill-save", "reopened"):
                drc = json.loads((runner.reports / f"native-{stage}.json").read_text(encoding="utf-8"))
                failed = {r["items"][0]["uuid"] for r in drc["violations"] if r["type"] == "track_width"}
                self.assertEqual(failed, expected_bad, stage)

