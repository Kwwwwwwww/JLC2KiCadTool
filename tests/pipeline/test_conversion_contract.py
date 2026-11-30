"""Exercise the public selection, export and verification contracts."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import importlib
import json
import unittest
from unittest.mock import patch

from test_epro2_direct import add_log, header, line
from jlc2kicad_tool.cli import main
from jlc2kicad_tool.native.backend import CommandResult
from jlc2kicad_tool.native.precision import COMMIT, VERSION
from jlc2kicad_tool.pipeline.epro2_direct import _native_board
from jlc2kicad_tool.verify.kicad_drc import KiCadRunner
from jlc2kicad_tool.source.epro2 import read_epro2
from jlc2kicad_tool.source.epro2_design import DesignCatalog


def archive(path):
    contents = [("BOARD", "bad", {"title": "Incomplete"}), ("BOARD", "board", {"title": "Working"}),
                ("PCB", "pcb", {"board": "board"}), ("SCH", "sch", {"board": "board", "title": "Sheet"}),
                ("SCH_PAGE", "page", {"schematic": "sch"}), ("PCB", "orphan", {"board": "gone"})]
    add_log(path, *(record for kind, key, data in contents for record in (header(kind, key), line("META", 1, data))))


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


class ConversionContractTests(unittest.TestCase):
    def test_invalid_sibling_does_not_hide_design_and_standalone_schematic_is_written(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "example.epro2"
            archive(source)
            catalog = DesignCatalog(read_epro2(source, effective=True))
            self.assertEqual(catalog.resolve(catalog.select("Working")[0]).pcb.uuid, "pcb")
            with self.assertRaisesRegex(ValueError, "one SCH and one PCB"):
                catalog.resolve(catalog.select("bad")[0])
            result = StringIO()
            with redirect_stdout(result):
                self.assertEqual(main(["inspect", str(source)]), 0)
            inventory = json.loads(result.getvalue())
            self.assertEqual(len(inventory["boards"]), 2)
            self.assertTrue(inventory["diagnostics"])
            with redirect_stdout(StringIO()):
                code = main(["--kicad-cli", str(root / "missing"), "convert", str(source), "--schematic-only",
                             "--design", "sch", "-o", str(root / "out")])
            self.assertEqual(code, 0)
            row, = load(root / "out/summary.json")["designs"]
            self.assertEqual(row["write"]["status"], "WRITTEN")
            self.assertTrue(Path(row["project"]).is_file())
            self.assertNotIn("board", load(Path(row["project"])))
            self.assertEqual(row["source_coverage"]["status"], "PARTIAL")
            self.assertEqual(row["native_readback"]["status"], "FAILED")
            self.assertEqual(row["drc"]["status"], "NOT_APPLICABLE")

    def test_batch_continues_after_collision_and_reports_invalid_layout(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, out = root / "sources", root / "target"
            for name in ("a", "b", "c"):
                project = source / name
                project.mkdir(parents=True)
                archive(project / "source.epro2")
            (source / "c/extra.epro2").touch()
            (out / "a").mkdir(parents=True)
            prior = out / "a/summary.json"
            prior.write_text("existing output")
            (source / "b/unused.step").touch()
            with redirect_stderr(StringIO()), redirect_stdout(StringIO()):
                code = main(["batch", str(source), "-o", str(out), "--schematic-only", "--no-3d",
                             "--no-verify", "--native-threads", "2", "--discard-work"])
            self.assertEqual(code, 1)
            a, b, c = load(out / "batch-summary.json")["jobs"]
            self.assertEqual([item["status"] for item in (a,b,c)], ["FAILED","WRITTEN","FAILED"])
            self.assertEqual(prior.read_text(), "existing output")
            self.assertNotIn("summary", a)
            self.assertEqual(len(c["candidates"]), 2)
            result = load(Path(b["summary"]))
            self.assertEqual(result["native_threads"], 2)
            self.assertEqual(result["designs"][0]["native_readback"]["status"], "SKIPPED")

    def test_multi_board_assembly_requires_an_explicit_board_and_step(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            source = folder / "two.epro2"
            archive(source)
            assembly = folder / "assembly.step"
            assembly.touch()
            for index, options in enumerate(([], ["--design", "Working"], ["--step", str(assembly)])):
                out = folder / str(index)
                with redirect_stderr(StringIO()):
                    self.assertEqual(main(["convert", str(source), "-o", str(out), *options]), 1)
                self.assertIn("--design", load(out / "summary.json")["error"])
                self.assertFalse(any(out.glob("*/project.kicad_pro")))

    def test_readback_block_retains_original_and_drc_evidence(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = KiCadRunner(root / "unused", root / "work")
            runner.work.mkdir()
            board = root / "project.kicad_pcb"
            board.write_text("original PCB")
            def mismatch(runner, project, source, *, report, drc_before_save):
                self.assertFalse(drc_before_save)
                self.assertEqual(project, root)
                (project / board.name).write_text("changed PCB")
                report.update(release_blocker="changed pad vertices", source_partition={"status": "PASSED"},
                              roundtrip_object_audit={"differences": [{"uuid": "pad-1"}]},
                              drc_status="COMPLETED", drc={"error": {"raw": 1}}, parity={}, unconnected_items=0)
            entry = {"native_readback": {"schematic": "PASSED"}}
            with patch("jlc2kicad_tool.pipeline.epro2_direct.readback", mismatch):
                _native_board(entry, runner, root, {})
            self.assertEqual(board.read_text(), "original PCB")
            self.assertEqual(entry["native_readback"]["pcb"], "FAILED")
            self.assertEqual(entry["native_readback"]["geometry"], "FAILED")
            self.assertEqual(entry["drc"]["counts"]["error"]["raw"], 1)
            self.assertEqual(load(Path(entry["independent_readback"]))["roundtrip_object_audit"]["differences"][0]["uuid"], "pad-1")

    def test_in_place_readback_keeps_refill_only_after_success(self):
        for outcome in ("success", "schematic failed", "native save failed"):
            with self.subTest(outcome=outcome), TemporaryDirectory() as tmp:
                root = Path(tmp)
                runner = KiCadRunner(root / "unused", root / "work")
                board = root / "project.kicad_pcb"
                board.write_bytes(b"original PCB")
                entry = {"native_readback": {"schematic": "FAILED" if outcome == "schematic failed" else "PASSED"}}

                def reopen(runner, project, source, *, report, drc_before_save):
                    self.assertEqual(project, root)
                    (project / board.name).write_bytes(b"native PCB")
                    if outcome == "native save failed":
                        raise OSError("native save failed")

                with patch("jlc2kicad_tool.pipeline.epro2_direct.readback", reopen):
                    _native_board(entry, runner, root, {})

                if outcome == "success":
                    self.assertEqual(board.read_bytes(), b"native PCB")
                    self.assertEqual((runner.work / "python-written.kicad_pcb").read_bytes(), b"original PCB")
                else:
                    self.assertEqual(board.read_bytes(), b"original PCB")
                    self.assertEqual(Path(entry["native_readback"]["retained_board"]), board)

    def test_identity_reused_across_runners_until_program_changes(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            cli = root / "kicad-cli"
            cli.touch()
            identities = {}
            def probe(cli, args, *unused):
                value = COMMIT if "commit" in args else VERSION
                return CommandResult(args, 0, value, "")
            with patch("jlc2kicad_tool.verify.kicad_drc.run_kicad", side_effect=probe) as run:
                for name in ("a", "b"):
                    KiCadRunner(cli, root/name, identity=identities).verify_runtime(root)
                self.assertEqual(run.call_count, 2)
                cli.write_bytes(b"replaced")
                run.side_effect = lambda *a: CommandResult([], 0, "wrong", "")
                with self.assertRaises(RuntimeError):
                    KiCadRunner(cli, root/"c", identity=identities).verify_runtime(root)
                self.assertEqual(run.call_count, 3)

    def test_doctor_reports_missing_optional_cad_separately(self):
        with TemporaryDirectory() as tmp:
            cli = Path(tmp) / "kicad-cli"
            cli.touch()
            real_import = importlib.import_module
            def without_step(name, package=None):
                if name.endswith(".cad_adapter"):
                    raise ImportError("missing optional OCP")
                return real_import(name, package)
            output = StringIO()
            with redirect_stdout(output), patch("importlib.import_module", side_effect=without_step), patch(
                    "jlc2kicad_tool.native.backend.run_analysis_kicad",
                    side_effect=[CommandResult([], 0, VERSION, ""), CommandResult([], 0, COMMIT, "")]):
                self.assertEqual(main(["--kicad-cli", str(cli), "doctor"]), 0)
            status = json.loads(output.getvalue())
            self.assertTrue(status["core"]["available"])
            self.assertTrue(status["kicad"]["available"])
            self.assertFalse(status["step"]["available"])
