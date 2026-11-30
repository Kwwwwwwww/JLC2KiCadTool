"""Direct-writer source, guard, and original-KiCad round-trip tests."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile
import json
import os
import unittest

from jlc2kicad_tool.conversion.pcb.epro2_board import _footprint, via_tenting
from jlc2kicad_tool.conversion.pcb.epro2_geometry import arc_mid, pcb_xy, single_polygon
from jlc2kicad_tool.kicad.kicad_document import nodes, one, prop, read, value, write
from jlc2kicad_tool.pipeline.epro2_direct import convert_direct, source_aliases
from jlc2kicad_tool.project.project_files import save_json
from jlc2kicad_tool.conversion.schematic.epro2_schematic import Nets, place_pin, wire_data
from jlc2kicad_tool.source.epro2 import Document, Epro2Error, Record, Snapshot, read_epro2
from jlc2kicad_tool.source.epro2_design import Coverage, LIBRARY, by_parent, designs, expr, lib_table
from jlc2kicad_tool.verify.epro2_readback import _board_inventory, _roundtrip_geometry, project_closure, readback, source_partition


def add_log(path, *lines):
    with ZipFile(path, "w") as z:
        z.writestr("project2.json", "{}")
        z.writestr("snapshot.epru", "\n".join(lines) + "\n")


def header(kind, uuid, client=None):
    return json.dumps({"type": "DOCHEAD"}) + "||" + json.dumps({"docType": kind, "uuid": uuid, "client": client}) + "|"


def line(kind, ticket, data, identity=None):
    payload = {"type": kind, "ticket": ticket}
    if identity is not None:
        payload["id"] = identity
    return json.dumps(payload) + "||" + json.dumps(data) + "|"


def snapshot(*documents):
    return Snapshot(Path("mock.epro2"), "", "mock.epru", {}, list(documents), [])


class LiteralNetAliasTest(unittest.TestCase):
    def test_source_names_and_native_identifiers_remain_distinct(self):
        records = [
            Record("NET", ("NET", "GPIO/ALT/CFG"), 1, 10, {}),
            Record("PAD_NET", ("PAD_NET", "part", "1", "pad"), 2, 11, {"padNet": "/literal"}),
            Record("NET", ("NET", "unchanged"), 3, 12, {}),
            Record("NET", ("NET", "BUS/CLK_P"), 4, 13, {"differentialName": "pair", "isPositiveNet": True}),
            Record("NET", ("NET", "BUS/CLK_N"), 5, 14, {"differentialName": "pair", "isPositiveNet": False}),
        ]
        table = {r["old"]: r for r in source_aliases(SimpleNamespace(records=records))}
        self.assertEqual(table["GPIO/ALT/CFG"]["schematic"], "GPIO/ALT/CFG")
        self.assertEqual(table["GPIO/ALT/CFG"]["new"], "GPIO{slash}ALT{slash}CFG")
        self.assertEqual(table["/literal"]["source_line"], 11)
        self.assertEqual(table["/literal"]["new"], "{slash}literal")
        self.assertEqual(table["BUS/CLK_P"]["new"], "BUS_CLK_P")
        self.assertNotIn("unchanged", table)

    def test_colliding_or_mixed_literal_escape_is_rejected(self):
        for names in (("A/B", "A{slash}B"), ("A/B", "a{SLASH}b"), ("A{slash}B/C",)):
            with self.subTest(names=names), self.assertRaisesRegex(Epro2Error, "ambiguous literal slash"):
                source_aliases(SimpleNamespace(records=[
                    Record("NET", ("NET", name), n, n, {}) for n, name in enumerate(names)]))


class EffectiveSnapshotTest(unittest.TestCase):
    def test_full_body_updates_client_order_and_record_deletion(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "mock.epro2"
            add_log(path, header("PCB", "pcb", "2"), line("META", 3, {"a": 9}),
                    line("LINE", 1, {"width": 4}, "x"), line("LINE", 2, "", "x"),
                    header("PCB", "pcb", "1"), line("META", 3, {"title": "latest"}),
                    line("LINE", 1, {"width": 3}, "x"))
            effective = read_epro2(path, effective=True)
            doc, = effective.documents
            row, = doc.records
            self.assertEqual(row.data, {"title": "latest"})
            self.assertEqual(row.line, 6)
            self.assertIn("record_deleted", [d["code"] for d in effective.diagnostics])
            self.assertEqual(len(read_epro2(path).documents), 2)

    def test_font_at_physical_eof_requires_a_complete_font_record(self):
        # The thermal export ends in this document/record shape without a
        # delimiter or line break. The two JSON values are still complete.
        decl = header("FONT", "FONT")
        font = line("FONT", 4, {"width": 13, "height": 20, "path": [[0, 0, "L", 1, 1]]},
                    json.dumps(["|USB|", "Consolas", 6, 10, 0, 0, 1, 0]))
        bare = font.removesuffix("|")
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "font.epro2"
            for tail, code in ((bare, "final_font_terminator_absent"),
                               (bare + "\n" + font, "unparsed_line"),
                               (bare + "\n", "unparsed_line"),
                               (bare[:-1], "unparsed_line"),
                               (bare + " trailing", "unparsed_line")):
                with self.subTest(tail=tail):
                    with ZipFile(source, "w") as z:
                        z.writestr("project2.json", "{}")
                        z.writestr("snapshot.epru", decl + "\n" + tail)
                    result = read_epro2(source, effective=True)
                    self.assertEqual(result.diagnostics[0]["code"], code)
                    self.assertEqual(result.diagnostics[0]["line"], 2)
                    if code == "final_font_terminator_absent":
                        self.assertEqual(result.documents[0].records[0].data["width"], 13)
                        self.assertEqual(read_epro2(source).diagnostics[0]["code"], "unparsed_line")

    def test_via_tenting_maps_only_the_proven_per_side_sentinel(self):
        (tenting,) = via_tenting({"topSolderExpansion": -1000, "bottomSolderExpansion": None})
        self.assertEqual(str(value(tenting, "front")), "yes")
        self.assertIsNone(value(tenting, "back", None))
        (both,) = via_tenting({"topSolderExpansion": -1000, "bottomSolderExpansion": -1000})
        self.assertEqual(str(value(both, "back")), "yes")
        self.assertEqual(via_tenting({}), [])
        with self.assertRaisesRegex(Epro2Error, "via-local mask"):
            via_tenting({"topSolderExpansion": 4.0})

    def test_unordered_equal_ticket_is_not_guessed(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "mock.epro2"
            add_log(path, header("PCB", "pcb"), line("LINE", 2, {"width": 5}, "x"),
                    line("LINE", 2, {"width": 4}, "x"))
            result = read_epro2(path, effective=True)
            self.assertEqual(result.documents[0].records, [])
            self.assertEqual(result.diagnostics[0]["code"], "ambiguous_latest_record")

    def test_document_tombstone_and_missing_board_block_conversion(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "mock.epro2"
            add_log(path, header("BOARD", "gone"), line("META", 1, {"title": "Gone"}),
                    line("DELETE_DOC", 2, {"isDelete": True}), header("PCB", "pcb"),
                    line("META", 1, {"board": "gone"}))
            result = read_epro2(path, effective=True)
            self.assertEqual([doc.uuid for doc in result.documents], ["pcb"])
            with self.assertRaisesRegex(Epro2Error, "uniquely declared BOARD"):
                designs(result)
            self.assertEqual(convert_direct(path, root / "out", root / "unused", verify=False), 1)
            self.assertEqual(json.loads((root / "out/summary.json").read_text(encoding="utf-8"))["status"], "FAILED")

    def test_retired_v2_cli_is_rejected_before_writing(self):
        from jlc2kicad_tool.cli import main
        with TemporaryDirectory() as tmp:
            output = Path(tmp) / "out"
            with self.assertRaises(SystemExit) as error:
                main(["convert", "foo.epro", "-o", str(output)])
            self.assertEqual(error.exception.code, 2)
            self.assertFalse(output.exists())


class GeometryAndTopologyTest(unittest.TestCase):
    def test_source_units_axes_rotation_and_mirror(self):
        self.assertEqual(pcb_xy((2, 4), (10, 5)), (10.0508, 4.8984))
        mid = arc_mid((1, 0), (0, 1), 90)
        self.assertAlmostEqual(mid[0], 2**-.5)
        self.assertAlmostEqual(mid[1], 2**-.5)
        item = SimpleNamespace(row=SimpleNamespace(data={"x": 40, "y": 90, "rotation": 90, "isMirror": True}))
        self.assertEqual(place_pin((3, 4), item), (36, 87))
        with self.assertRaises(Epro2Error):
            arc_mid((0, 0), (1, 0), 900)

    def test_reversed_artwork_edge_mapped_only_with_proof(self):
        shape = [9, 0, "L", 8, 0, 0, 8, 0, 0, 9, 0]
        proof = []
        self.assertTrue(single_polygon(shape, retraces=proof))
        self.assertLess(proof[0]["area_conservation_error_mm2"], 1e-12)
        with self.assertRaisesRegex(Epro2Error, "simple"):
            single_polygon(shape)
        with self.assertRaisesRegex(Epro2Error, "unverified path"):
            single_polygon([0, 0, "UNKNOWN", 10, 10])

    def test_point_net_uses_a_real_terminal(self):
        data = {"lineGroup": "w", "startX": 40, "startY": 90, "endX": 40, "endY": 90}
        doc = Document("SCH_PAGE", "sheet", 1, [Record("WIRE", "w", 1, 2, {}),
                       Record("LINE", "p", 1, 3, data),
                       Record("ATTR", "net", 1, 4, {"parentId": "w", "key": "NET", "value": "N", "valueVisible": False})])
        inst = SimpleNamespace(row=SimpleNamespace(data={"x": 40, "y": 90, "rotation": 0}))
        item = SimpleNamespace(instance=inst, kind=2, active_pins=[SimpleNamespace(point=(0, 0))])
        evidence = Coverage(snapshot(doc))
        edges, labels, _ = wire_data(doc, by_parent(doc), [item], evidence)
        self.assertEqual(edges, [])
        self.assertEqual(labels[0][:2], ("N", (40, 90)))
        self.assertFalse(evidence.incomplete)
        invalid = Coverage(snapshot(doc))
        _, labels, _ = wire_data(doc, by_parent(doc), [], invalid)
        self.assertEqual(labels, [])
        self.assertTrue(invalid.incomplete)

    def test_equal_parser_numeric_coordinates_get_one_canonical_root(self):
        nets = Nets()
        first, same = ("doc", (10, 4)), ("doc", (10., 4.))
        nets.root(first)
        self.assertEqual(repr(nets.root(first)), repr(nets.root(same)))

    def test_empty_mandatory_footprint_fields_have_stable_identities(self):
        doc = Document("FOOTPRINT", "lib", 1, [Record("META", "meta", 1, 2, {"title": "package"}),
                       Record("CANVAS", "canvas", 1, 3, {"originX": 0, "originY": 0})])
        traces = Coverage(snapshot(doc))
        first, second = (_footprint(doc, "package", traces) for _ in range(2))
        fields = {f[1]: value(f, "uuid") for f in nodes(first, "property")}
        self.assertEqual(first, second)
        self.assertEqual(set(fields), {"Reference", "Value", "Datasheet", "Description"})
        self.assertEqual(len(set(fields.values())), 4)
        self.assertTrue(all(fields.values()))

    def test_same_number_pins_require_the_same_source_and_reopened_net(self):
        pins = [{"ref": "X", "pin": "0", "source_group": "first", "target_net": "N"} for _ in range(2)]
        xml = {("X", "0"): [{"net_index": 1, "net": "N"}]}
        self.assertTrue(source_partition(pins, xml)["shared_pin_numbers"][0]["same_net"])
        pins[1]["source_group"] = "different"
        self.assertFalse(source_partition(pins, xml)["shared_pin_numbers"][0]["same_net"])


class ProjectClosureTest(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.project = Path(scratch.name)
        (self.project / "project.kicad_pro").write_text("{}", encoding="utf-8")
        write(self.project / "fp-lib-table", lib_table("fp_lib_table", LIBRARY + ".pretty"))
        write(self.project / "sym-lib-table", lib_table("sym_lib_table", LIBRARY + ".kicad_sym"))
        self.fp = self.project / (LIBRARY + ".pretty")
        self.fp.mkdir()
        write(self.fp / "SMD.kicad_mod", expr("footprint", "SMD"))
        self.sym = self.project / (LIBRARY + ".kicad_sym")
        write(self.sym, expr("kicad_symbol_lib", expr("symbol", "Device")))
        write(self.project / "project.kicad_pcb", expr("kicad_pcb", expr("footprint", LIBRARY+":SMD"), expr("segment")))
        write(self.project / "project.kicad_sch",
              expr("kicad_sch", expr("uuid", "root"), expr("sheet", expr("uuid", "child"),
              expr("property", "Sheetfile", "child.kicad_sch"))))
        write(self.project / "child.kicad_sch",
              expr("kicad_sch", expr("lib_symbols", expr("symbol", LIBRARY+":Device")),
                   expr("symbol", expr("lib_id", LIBRARY+":Device"), expr("property", "Reference", "U1")), expr("wire")))

    def test_project_closure_rejects_missing_child(self):
        self.assertEqual(project_closure(self.project)["electrical_instances"], 1)
        (self.project / "child.kicad_sch").rename(self.project / "not-the-declared-child.kicad_sch")
        with self.assertRaises(FileNotFoundError):
            project_closure(self.project)

    def test_native_netlist_conflicts_and_wrong_labels_block_release(self):
        runner = SimpleNamespace(work=self.project.parent)
        source = {"pins": [dict(ref="U1", pin="1", target_net="N1", source_group="g")]}
        for nets in (["N1"], ["N1", "N2"], ["WRONG"]):
            ends = {("U1", "1"): [dict(net=n, net_index=i) for i,n in enumerate(nets)]}
            with self.subTest(nets=nets), patch(
                    "jlc2kicad_tool.verify.epro2_readback.export_netlist", return_value=(ends, {"U1": [{}]})) as export:
                report = readback(runner, self.project, source, thorough=False)
                self.assertEqual(export.call_args.args[1], self.project)
            self.assertEqual(Path(report["project"]), self.project / "project.kicad_pro")
            self.assertEqual("release_blocker" in report, nets != ["N1"])
            self.assertEqual(report["source_partition"]["status"], "PASSED" if nets == ["N1"] else "FAILED")

    def test_missing_library_entry(self):
        write(self.sym, expr("kicad_symbol_lib", expr("symbol", "Wrong")))
        with self.assertRaisesRegex(Epro2Error, "missing"):
            project_closure(self.project)

    def test_nonempty_source_cannot_be_accepted_as_empty_board(self):
        write(self.project / "project.kicad_pcb", expr("kicad_pcb"))
        with self.assertRaisesRegex(Epro2Error, "empty schematic or board"):
            project_closure(self.project)


class OriginalKiCadRoundTripTest(unittest.TestCase):
    @unittest.skipUnless(os.getenv("JLC_TEST_EPRO2_SOURCE") and os.getenv("JLC_TEST_ORIGINAL_KICAD"),
                         "real direct-writer source and original KiCad are opt-in")
    def test_real_project_can_be_exported_refilled_and_reopened(self):
        source = Path(os.environ["JLC_TEST_EPRO2_SOURCE"])
        cli = Path(os.environ["JLC_TEST_ORIGINAL_KICAD"])
        with TemporaryDirectory() as tmp:
            result = Path(tmp) / "conversion"
            step = os.environ.get("JLC_TEST_EPRO2_STEP")
            with (patch("jlc2kicad_tool.pipeline.epro2_direct.read_epro2", wraps=read_epro2) as parse,
                  patch("jlc2kicad_tool.source.epro2.read_epro2", side_effect=AssertionError("archive was parsed twice")),
                  patch("jlc2kicad_tool.conversion.models3d.integration.save_json", wraps=save_json) as binding_report):
                self.assertEqual(convert_direct(source, result, cli, step=step), 0)
            parse.assert_called_once()
            binding_report.assert_called_once()
            summary = json.loads((result / "summary.json").read_text(encoding="utf-8"))
            entry, = summary["designs"]
            self.assertEqual(entry["write"]["status"], "WRITTEN")
            self.assertTrue(Path(entry["project"]).is_file())
            settings = json.loads(Path(entry["project"]).read_text(encoding="utf-8"))
            self.assertEqual(settings["board"]["design_settings"]["rule_severities"],
                             {"solder_mask_bridge": "ignore"})
            self.assertEqual(entry["source_coverage"]["status"], "PARTIAL")
            self.assertEqual(entry["native_readback"]["status"], "PASSED", entry["native_readback"])
            self.assertEqual(entry["drc"]["status"], "COMPLETED")
            raw_drc = json.loads(Path(entry["independent_readback"]).with_name("drc-reopened.json").read_bytes())
            self.assertFalse([finding for finding in raw_drc["violations"]
                              if finding["type"] == "solder_mask_bridge"])
            self.assertFalse((result / "_reopened").exists())
            if step:
                models = entry["models3d"]
                self.assertEqual(models["status"], "COMPLETE")
                self.assertEqual(models["bound"], entry["closure"]["board_counts"]["footprint"] - models["no_model_in_source"])
                if "JLC_TEST_DAC_BOARD" in os.environ:
                    self.assertEqual((models["bound"], models["no_model_in_source"], models["library"]["libraries_with_models"]),
                                     (96, 12, 27))
            else:
                self.assertEqual(entry["models3d"]["bound"], 0)
            audit = json.loads(Path(entry["independent_readback"]).read_text(encoding="utf-8"))
            self.assertEqual(audit["project"], entry["project"])
            self.assertEqual(audit["source_partition"]["status"], "PASSED")
            self.assertFalse(audit["roundtrip_object_audit"]["differences"])
            self.assertTrue(audit["models3d_roundtrip"])
            self.assertGreater(audit["filled_zones"], 0)
            self.assertGreater(audit["library_roundtrip"]["footprints"], 0)
            self.assertEqual(audit["invalid_outline"], 0)
            self.assertFalse(audit["source_partition"]["changed_connectivity"])
            if os.getenv("JLC_TEST_DAC_BOARD"):
                pcb = read(Path(entry["project"]).with_suffix(".kicad_pcb"))
                before = _board_inventory(read(Path(entry["independent_readback"]).parent / "python-written.kicad_pcb"))
                fp, = (f for f in nodes(pcb, "footprint") if prop(f, "Reference") == "X2")
                pad, = (p for p in nodes(fp, "pad") if p[1] == "1")
                pts = one(one(one(pad, "primitives"), "gr_poly"), "pts")
                pts[1][1] += 0.5
                audit = _roundtrip_geometry(before, _board_inventory(pcb))
                self.assertEqual([d["uuid"] for d in audit["differences"]], [value(pad, "uuid")])
