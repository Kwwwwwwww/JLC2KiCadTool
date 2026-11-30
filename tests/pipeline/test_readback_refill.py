import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from jlc2kicad_tool.native.backend import CommandResult
from jlc2kicad_tool.native.precision import COMMIT, VERSION, write_launcher
from jlc2kicad_tool.verify.kicad_drc import KiCadRunner, record_drc_run


class ReadbackRefillTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.board = self.root / "project.kicad_pcb"
        self.board.write_bytes(b"original")
        self.runner = KiCadRunner(self.root / "kicad-cli.exe", self.root / "work", maximum_threads=2)
        self.python = self.root / "python.exe"
        write_launcher(self.root, self.runner.cli, maximum_threads=2)

    def test_verified_worker_installs_only_complete_board_and_records_timings(self):
        self.python.touch()
        def refill(executable, args, cwd, runtime, timeout):
            self.assertEqual(executable, self.python)
            self.assertEqual(args[-2:], [VERSION, COMMIT])
            self.assertEqual(Path(args[-4]), self.board)
            cfg = (runtime / "kicad-config/10.0/kicad_advanced").read_text()
            self.assertIn("MaximumThreads=2", cfg)
            self.assertIn("TriangulateSimplificationLevel=10", cfg)
            staged = Path(args[-3])
            staged.write_bytes(b"filled")
            staged.with_suffix(".kicad_pro").write_bytes(b"unwanted settings")
            return CommandResult(args, 0, json.dumps(dict(version=VERSION, commit=COMMIT, zones=2)), "")
        with patch.object(self.runner, "_probe"), patch("jlc2kicad_tool.verify.kicad_drc.run_kicad", side_effect=refill):
            result = self.runner.prepare_readback_board(self.root)
        self.assertEqual(result["full_drc_runs"], 0)
        self.assertEqual(self.board.read_bytes(), b"filled")
        self.assertFalse(self.board.with_suffix(".kicad_pro").exists())
        self.assertTrue((self.runner.commands / "pcb-refill-only.json").is_file())

    def test_cli_audit_fallback_and_explicit_before_save_check(self):
        for variant in ("missing interpreter", "missing matching bindings", "explicit audit"):
            with self.subTest(variant=variant):
                if variant != "missing interpreter":
                    self.python.touch()
                def emit_report(args, *unused, **options):
                    path = Path(args[args.index("-o") + 1])
                    path.parent.mkdir(exist_ok=True)
                    path.write_text(json.dumps(dict(violations=[], schematic_parity=[], unconnected_items=[])))
                    return CommandResult(args, 0, "", "")
                with patch.object(self.runner, "_probe"), patch.object(self.runner, "run", side_effect=emit_report) as cli, patch(
                        "jlc2kicad_tool.verify.kicad_drc.run_kicad", return_value=CommandResult([], 78, "", "unavailable")) as worker:
                    result = self.runner.prepare_readback_board(self.root, drc_before_save=variant == "explicit audit")
                self.assertEqual(worker.call_count, int(variant == "missing matching bindings"))
                self.assertEqual(result["full_drc_runs"], 1)
                args = cli.call_args.args[0]
                self.assertEqual(args[:2], ["pcb", "drc"])
                self.assertTrue({"--refill-zones", "--save-board", "--all-track-errors", "--schematic-parity",
                                 "--severity-all"} <= set(args))

    def test_historical_drc_reports_do_not_count_as_new_runs(self):
        protocol = {"full_drc_runs": 0}
        miss = CommandResult([], 0, "", "", evidence_cache={"status": "miss"})
        hit = CommandResult([], 0, "", "", evidence_cache={"status": "hit"})
        record_drc_run(protocol, miss, "before.json")
        record_drc_run(protocol, hit, "reopened.json")
        self.assertEqual(protocol, {"full_drc_runs": 1, "historical_reports": ["reopened.json"]})

    def test_audit_requires_an_actual_complete_drc_report(self):
        self.runner.work.mkdir()
        report = self.runner.work / "drc-refill-save.json"
        with patch.object(self.runner, "run"):
            with self.assertRaises(FileNotFoundError):
                self.runner.prepare_readback_board(self.root, drc_before_save=True)
            report.write_text('{"violations": []}')
            with self.assertRaisesRegex(ValueError, "Incomplete native DRC report"):
                self.runner.prepare_readback_board(self.root, drc_before_save=True)

    def test_partial_output_invalid_identity_or_missing_board_blocks_replacement(self):
        self.python.touch()
        for variant in ("process failed", "wrong commit", "no output", "empty output"):
            with self.subTest(variant=variant):
                def failed(exe, args, *unused):
                    target = Path(args[-3])
                    if variant != "no output":
                        target.write_bytes(b"" if variant == "empty output" else b"incomplete")
                    evidence = dict(version=VERSION, commit="unknown" if variant == "wrong commit" else COMMIT)
                    return CommandResult(args, int(variant == "process failed"), json.dumps(evidence), "save failed")
                with patch.object(self.runner, "_probe"), patch.object(self.runner, "run") as cli, patch(
                        "jlc2kicad_tool.verify.kicad_drc.run_kicad", side_effect=failed):
                    with self.assertRaises(RuntimeError):
                        self.runner.prepare_readback_board(self.root)
                cli.assert_not_called()
                self.assertEqual(self.board.read_bytes(), b"original")
