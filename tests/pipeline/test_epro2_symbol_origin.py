"""Exercise source symbol origins through the project library and sheet writer."""
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import unittest

from jlc2kicad_tool.kicad.kicad_document import nodes, one, value, write
from jlc2kicad_tool.verify.kicad_drc import KiCadRunner
from jlc2kicad_tool.conversion.schematic.epro2_schematic import render_schematic
from jlc2kicad_tool.source.epro2 import Document, Record, Snapshot
from jlc2kicad_tool.source.epro2_design import Coverage, Design, LIBRARY
from jlc2kicad_tool.verify.epro2_readback import export_netlist


def fixture(origins, symbol_offset=(10, 20)):
    origin_x, origin_y = symbol_offset
    symbol = Document("SYMBOL", "part-library", 1)
    page = Document("SCH_PAGE", "page", 1)

    def add(document, kind, identifier, **data):
        document.records.append(Record(kind, identifier, 1, len(document.records) + 2, data))

    add(symbol, "META", "meta", title="DualPin", docType=2)
    for i, data in enumerate(origins):
        add(symbol, "CANVAS", f"canvas-{i}", **data)
    for part, point, number in (("A", (5, 10), "1"), ("B", (-5, 0), "2")):
        add(symbol, "PART", part, BBOX=[-100, -200, 400, 500])
        add(symbol, "PIN", "pin-" + part, partId=part, x=origin_x + point[0], y=origin_y + point[1],
            length=5, rotation=0, pinShape="NONE")
        add(symbol, "ATTR", "number-" + part, parentId="pin-" + part, key="Pin Number", value=number)
    add(symbol, "RECT", "body", partId="A", dotX1=origin_x, dotY1=origin_y,
        dotX2=origin_x + 15, dotY2=origin_y + 20)
    add(page, "META", "meta", title="Example")
    instances = (
        ("first-A", "R1", "A", (100, 60), 0, False),
        ("second-A", "R2", "A", (200, 90), 90, True),
        ("first-B", "R1", "B", (280, 110), 270, False),
        ("second-B", "R2", "B", (300, 130), 180, False),
    )
    for identifier, reference, part, (x, y), rotation, mirror in instances:
        add(page, "COMPONENT", identifier, x=x, y=y, rotation=rotation, isMirror=mirror, partId=part,
            attrs={"Symbol": symbol.uuid, "Designator": reference})
    for i, (a, b, label) in enumerate((((105, 70), (190, 85), "N1"), ((280, 105), (305, 130), "N2"))):
        # Independent expected pin positions; an orthogonal bend isolates both nets.
        group = f"wire-{i}"
        add(page, "WIRE", group)
        add(page, "LINE", f"line-{i}-a", lineGroup=group, startX=a[0], startY=a[1], endX=b[0], endY=a[1])
        add(page, "LINE", f"line-{i}-b", lineGroup=group, startX=b[0], startY=a[1], endX=b[0], endY=b[1])
        add(page, "ATTR", f"label-{i}", parentId=group, key="NET", value=label, valueVisible=True, x=a[0], y=a[1])
    schematic = Document("SCH", "schematic", 1, [Record("META", "meta", 1, 2, {"title": "Fixture"})])
    snapshot = Snapshot(Path("fixture.epro2"), "fixture", "fixture.epru", {}, [symbol, page, schematic], [])
    design = Design(snapshot, None, None, schematic, (page,), {symbol.uuid: symbol})
    evidence = Coverage(snapshot)
    files, library, _, topology = render_schematic(design, {symbol.uuid: "DualPin"}, {}, {}, {}, evidence)
    return evidence, files, library, topology


class SymbolCanvasOriginTest(unittest.TestCase):
    def test_placed_ports_and_symbol_art_share_one_origin(self):
        evidence, files, library, topology = fixture([{"originX": 10, "originY": 20}])
        self.assertFalse(evidence.incomplete, evidence.diagnostics)
        self.assertEqual({(p["ref"], p["pin"]): (p["source_point"], p["source_net"]) for p in topology["pins"]},
                         {("R1", "1"): ((105, 70), "N1"), ("R2", "1"): ((190, 85), "N1"),
                          ("R1", "2"): ((280, 105), "N2"), ("R2", "2"): ((305, 130), "N2")})
        lib_symbol, = nodes(library, "symbol")
        cached, = nodes(one(files["sheet_01.kicad_sch"], "lib_symbols"), "symbol")
        self.assertEqual(cached[1], f"{LIBRARY}:DualPin")
        self.assertEqual(cached[2:], lib_symbol[2:])
        first, second = nodes(lib_symbol, "symbol")
        self.assertEqual(one(one(first, "pin"), "at")[1:], [1.27, -2.54, 0])
        self.assertEqual(one(one(second, "pin"), "at")[1:], [-1.27, 0, 0])
        self.assertEqual(one(one(first, "rectangle"), "start")[1:], [0, 0])
        self.assertEqual(one(one(first, "rectangle"), "end")[1:], [3.81, -5.08])
        self.assertEqual([value(x, "unit") for x in nodes(files["sheet_01.kicad_sch"], "symbol")], [1, 1, 2, 2])

    def test_zero_and_absent_canvas_preserve_coordinates(self):
        _, files, library, topology = fixture([{"originX": 0, "originY": 0}], (0, 0))
        _, missing_files, missing_library, missing_topology = fixture([], (0, 0))
        self.assertEqual((missing_files, missing_library), (files, library))
        fields = ("ref", "pin", "source_point", "source_net")
        self.assertEqual([[pin[k] for k in fields] for pin in missing_topology["pins"]],
                         [[pin[k] for k in fields] for pin in topology["pins"]])

    def test_invalid_or_ambiguous_canvas_is_diagnosed(self):
        for origins in [[{"originX": 10}], [{"originX": 10, "originY": "20"}],
                        [{"originX": 10, "originY": float("nan")}],
                        [{"originX": 10, "originY": 20}, {"originX": 1, "originY": 2}]]:
            with self.subTest(origins=origins):
                evidence, files, _, topology = fixture(origins)
                self.assertTrue(evidence.incomplete)
                self.assertEqual(topology["pins"], [])
                self.assertFalse(nodes(files["sheet_01.kicad_sch"], "symbol"))
                self.assertTrue(any("CANVAS" in row.get("reason", "") for row in evidence.diagnostics))

    @unittest.skipUnless(os.getenv("JLC_TEST_ORIGINAL_KICAD"), "original KiCad is opt-in")
    def test_rotated_mirrored_multiunit_export_uses_source_wires(self):
        _, files, library, _ = fixture([{"originX": 10, "originY": 20}])
        with TemporaryDirectory() as tmp:
            d = Path(tmp)
            initial = d / "initial"
            initial.mkdir()
            for filename, sheet in files.items():
                write(initial / filename, sheet)
            write(initial / (LIBRARY + ".kicad_sym"), library)
            (initial / "project.kicad_pro").write_text("{}", encoding="utf-8")
            relocated = initial.rename(d / "moved")
            cli = Path(os.environ["JLC_TEST_ORIGINAL_KICAD"])
            target = relocated / "schematic.xml"
            runner = KiCadRunner(cli, d / "_work")
            self.assertEqual(runner.run(["version"], relocated, "version").stdout.strip(), "10.0.6")
            exported, _ = export_netlist(runner, relocated, target, "export")
            self.assertEqual({pin: [n["net"] for n in items] for pin, items in exported.items()},
                             {("R1", "1"): ["N1"], ("R2", "1"): ["N1"],
                              ("R1", "2"): ["N2"], ("R2", "2"): ["N2"]})
