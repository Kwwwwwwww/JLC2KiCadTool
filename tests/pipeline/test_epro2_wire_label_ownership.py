"""Verify WIRE ownership at schematic crossings using the writer and native XML."""
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import unittest

from jlc2kicad_tool.kicad.kicad_document import nodes, one, write
from jlc2kicad_tool.verify.kicad_drc import KiCadRunner
from jlc2kicad_tool.conversion.schematic.epro2_schematic import render_schematic
from jlc2kicad_tool.source.epro2 import Document, Record, Snapshot
from jlc2kicad_tool.source.epro2_design import Coverage, Design, LIBRARY
from jlc2kicad_tool.verify.epro2_readback import export_netlist


def schematic_fixture(*, split_at_cross=False, ambiguous=False):
    symbol = Document("SYMBOL", "connector", 1)
    pages = tuple(Document("SCH_PAGE", name, 1) for name in ("first", "second"))

    def add(doc, kind, identifier, **data):
        doc.records.append(Record(kind, identifier, 1, len(doc.records)+2, data))

    def wire(doc, name, points, net=None, at=None):
        add(doc, "WIRE", name)
        for index, ((ax, ay), (bx, by)) in enumerate(zip(points, points[1:])):
            add(doc, "LINE", name+str(index), lineGroup=name, startX=ax, startY=ay, endX=bx, endY=by)
        if net:
            add(doc, "ATTR", name+"-net", parentId=name, key="NET", value=net, valueVisible=True,
                x=at[0], y=at[1])

    add(symbol, "META", "meta", title="SinglePin", docType=2)
    add(symbol, "PART", "A")
    add(symbol, "PIN", "pin", partId="A", x=0, y=0, length=5, rotation=0, pinShape="NONE",
        type="PASSIVE")
    add(symbol, "ATTR", "pin-num", parentId="pin", key="Pin Number", value="1")
    for doc, terms in zip(pages, (((20, 50), (80, 50), (50, 20), (50, 80), (70, 90), (50, 65)),
                                 ((100, 100), (140, 100))), strict=True):
        add(doc, "META", "meta", title=doc.uuid)
        for i, (x, y) in enumerate(terms):
            ref = f"J{i+1 if doc == pages[0] else i+7}"
            add(doc, "COMPONENT", ref, x=x, y=y, rotation=0, isMirror=False, partId="A",
                attrs={"Symbol": symbol.uuid, "Designator": ref})

    crossing = [(50, 50)] if split_at_cross else []
    wire(pages[0], "horizontal", [(20, 50), *crossing, (80, 50)], "H", (50, 50))
    wire(pages[0], "vertical", [(50, 20), *crossing, (50, 80)], "V", (50, 20))
    wire(pages[0], "branch", [(70, 50), (70, 90)])
    wire(pages[1], "other-page", [(100, 100), (140, 100)], "H", (100, 100))
    if ambiguous:
        wire(pages[0], "point", [(50, 50), (50, 50)], "unassigned", (50, 50))
        add(pages[0], "ATTR", "orphan", parentId="missing", key="NET", value="unresolved", x=50, y=50)

    sch = Document("SCH", "root", 1, [Record("META", "meta", 1, 2, {"title": "Crossing"})])
    snapshot = Snapshot(Path("fixture.epro2"), "fixture", "fixture.epru", {}, [symbol, *pages, sch], [])
    design = Design(snapshot, None, None, sch, pages, {symbol.uuid: symbol})
    evidence = Coverage(snapshot)
    files, library, _, topology = render_schematic(design, {symbol.uuid: "SinglePin"}, {}, {}, {}, evidence)
    return evidence, files, library, topology


def partition(pins):
    groups = defaultdict(set)
    for pin in pins:
        groups[pin["source_group"]].add(pin["ref"])
    return {frozenset(group) for group in groups.values()}


def junction_points(files, topology):
    shift = topology["pages"][0]["offset_mm"]
    return {tuple(round((mm-origin)/.254, 5) for mm, origin in zip(one(j, "at")[1:], shift, strict=True))
            for j in nodes(files["sheet_01.kicad_sch"], "junction")}


PARTITION = {frozenset(("J1", "J2", "J5", "J7", "J8")), frozenset(("J3", "J4", "J6"))}


class WireLabelOwnershipTest(unittest.TestCase):
    def test_label_follows_its_wire_and_keeps_real_connections(self):
        evidence, files, _, topology = schematic_fixture()
        self.assertFalse(evidence.incomplete, evidence.diagnostics)
        self.assertEqual(partition(topology["pins"]), PARTITION)
        self.assertEqual(junction_points(files, topology), {(70, 50)})
        event, = [x for x in evidence.objects if "near a nonconnecting crossing" in x["target"]]
        self.assertEqual(tuple(event["source_point"]), (50, 50))
        self.assertEqual(tuple(event["target_source_point"]), (45, 50))

    def test_source_split_endpoints_create_a_real_junction(self):
        evidence, files, _, topology = schematic_fixture(split_at_cross=True)
        self.assertFalse(evidence.incomplete, evidence.diagnostics)
        self.assertIn((50, 50), junction_points(files, topology))
        self.assertEqual(partition(topology["pins"]), {frozenset(f"J{i}" for i in range(1, 9))})

    def test_point_label_without_unique_owner_is_diagnosed(self):
        evidence, files, _, topology = schematic_fixture(ambiguous=True)
        self.assertTrue(evidence.incomplete)
        self.assertEqual(partition(topology["pins"]), PARTITION)
        self.assertNotIn((50, 50), junction_points(files, topology))
        reasons = [x["reason"] for x in evidence.diagnostics]
        self.assertTrue(any("point-net WIRE cannot identify" in reason for reason in reasons), reasons)
        self.assertTrue(any("NET attribute does not identify" in reason for reason in reasons), reasons)

    @unittest.skipUnless(os.getenv("JLC_TEST_ORIGINAL_KICAD"), "original KiCad is opt-in")
    def test_native_reopened_xml_matches_crossing_tap_and_cross_page_partition(self):
        _, files, library, _ = schematic_fixture()
        with TemporaryDirectory() as temp:
            root = Path(temp)
            staged = root / "staged"
            staged.mkdir()
            for basename, sheet in files.items():
                write(staged / basename, sheet)
            write(staged / (LIBRARY+".kicad_sym"), library)
            (staged / "project.kicad_pro").write_text("{}", encoding="utf-8")
            reopened = staged.rename(root / "reopened")
            runner = KiCadRunner(Path(os.environ["JLC_TEST_ORIGINAL_KICAD"]), root/"work")
            self.assertEqual(runner.run(["version"], reopened, "version").stdout.strip(), "10.0.6")
            pins, _ = export_netlist(runner, reopened, root/"out.xml", "netlist")
            groups = defaultdict(set)
            for (ref, pin), rows in pins.items():
                self.assertEqual(pin, "1")
                row, = rows
                groups[row["net"]].add(ref)
            self.assertEqual({frozenset(group) for group in groups.values()}, PARTITION)
