"""V2/V3 rule-source pairing, including real export fields and cache geometry."""
import json
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

from jlc2kicad_tool.source.epro2 import (Document, Epro2Error, Record, compare_geometry,
                                        discover_epro2, read_epro2)


def row(kind, identifier, payload):
    header = {"type": kind, "ticket": 1}
    if identifier is not None:
        header["id"] = identifier if isinstance(identifier, str) else json.dumps(identifier)
    return f"{json.dumps(header)}||{json.dumps(payload, ensure_ascii=False)}|"


def archive(path, *records):
    with ZipFile(path, "w") as z:
        z.writestr("project2.json", '{"title":"fixture","editorVersion":"3.2.149"}')
        z.writestr("project.epru", "\n".join(records))


class Epro2Tests(unittest.TestCase):
    def test_scope_and_diagnostics(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "resolved.epro2"
            anchor = row("NET", ["NET", "A||B"], {"retLine": True})
            archive(path, row("DOCHEAD", None, {"docType": "FOOTPRINT", "uuid": "fp"}), anchor,
                    row("DOCHEAD", None, {"docType": "PCB", "uuid": "id"}), anchor, anchor, "bad",
                    row("DOCHEAD", None, {"docType": "BLOB", "uuid": "BLOB"}),
                    row("BLOB", "svg", {"blob": "body"}).removesuffix("|"))
            snapshot = read_epro2(path)
            self.assertEqual([r.line for r in snapshot.pcb("id").records], [4, 5])
            self.assertEqual(snapshot.pcb("id").records[0].identifier, ("NET", "A||B"))
            self.assertEqual([e["code"] for e in snapshot.diagnostics],
                             ["duplicate_record", "unparsed_line", "final_blob_terminator_absent"])
            partner, _ = discover_epro2(Path(tmp) / "different-name.epro", "id")
            self.assertEqual(partner.path, path)
            archive(Path(tmp) / "duplicate.epro2", row("DOCHEAD", None, {"docType": "PCB", "uuid": "id"}))
            with self.assertRaisesRegex(Epro2Error, "multiple"):
                discover_epro2(Path(tmp) / "different-name.epro", "id")

    def test_geometry_keeps_multiplicity_and_ignores_transport_ids(self):
        # dac route and probe through-hole pad from the V2/V3 fixture exports.
        v2 = [
            ["LINE", "e917", 0, "$3N1479", 1, 160, 1750.34, 160, 1679.1169, 10, 0],
            ["PAD", "e152", 0, "GND", 12, "2", 1644.38, 47.5, 0, ["SLOT", 39.37, 19.686],
             ["OVAL", 78.74, 27.559], [], -.001, 0, 0, 1, 0, 2, 2, 0, 0, 1],
        ]
        records = [
            Record("LINE", "e80", 1469, 10, {"layerId": 1, "netName": "$3N1479", "width": 10,
                                           "startX": 160, "startY": 1679.1169, "endX": 160, "endY": 1750.34}),
            Record("PAD", "e6485", 701, 20, {"layerId": 12, "netName": "GND", "num": "2", "centerX": 1644.38,
                                           "centerY": 47.5, "padAngle": 0, "hole": {"holeType": "SLOT",
                                           "width": 39.37, "height": 19.686}, "defaultPad": {"padType": "OVAL",
                                           "width": 78.74, "height": 27.559}, "specialPad": [], "padOffsetX": -.001,
                                           "padOffsetY": 0, "relativeAngle": 0, "plated": True}),
        ]
        doc = Document("PCB", "id", 1, records)
        self.assertTrue(compare_geometry(v2, doc)["matches"])
        result = compare_geometry(v2 + v2[:1], doc)
        self.assertFalse(result["matches"])
        self.assertEqual(result["objects"]["LINE"]["v2_only"], 1)

    def test_poured_cache_gate_matches_owner_outline_and_reports_mm2(self):
        a = [[0, 0, "L", 20, 0, 20, 20, 0, 20]]
        b = [[0, 0, "L", 10, 0, 10, 10, 0, 10]]
        v2 = [["POUR", "old", 0, "GND", 1, 0.2, "P1", 2, a, ["SOLID", 8], 0, 0],
              ["POURED", "cache", "old", 0, True, b]]
        pour = Record("POUR", "new", 10, 2, {"layerId": 1, "netName": "GND", "name": "P1", "order": 2,
                      "width": 0.2, "pourType": {"pourType": "SOLID", "fineness": 8}, "keepIsland": False, "path": a})
        filled = {"fill": True, "strokeWidth": 0, "path": b}
        doc = Document("PCB", "id", 1, [pour, Record("POURED", ("POURED", "new"), 11, 3, {"pourFill": [filled]})])
        measurement = compare_geometry(v2, doc)["poured"]
        self.assertTrue(measurement["matches"])
        self.assertEqual(measurement["owners"][0]["name"], "P1")
        self.assertAlmostEqual(measurement["owners"][0]["v2_area_mm2"], 2.54 ** 2)
        filled["path"] = [[0, 0, "L", 8, 0, 8, 10, 0, 10]]
        changed = compare_geometry(v2, doc)["poured"]
        self.assertFalse(changed["matches"])
        self.assertGreater(changed["owners"][0]["xor_mm2"], 0.25)
