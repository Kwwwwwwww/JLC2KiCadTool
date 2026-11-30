"""Source VIA layer masks and their verified KiCad representation."""
import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from gerbonara import GerberFile, MM
from gerbonara.graphic_objects import Flash

from jlc2kicad_tool.conversion.pcb.epro2_board import _via_land_options
from jlc2kicad_tool.kicad.kicad_document import nodes, read, value
from jlc2kicad_tool.verify.kicad_drc import KiCadRunner
from jlc2kicad_tool.source.epro2 import Epro2Error


class ViaLandModeTest(unittest.TestCase):
    def test_full_mask_is_relative_to_the_active_inner_layers(self):
        for inner in ([15, 16], [15, 16, 17, 18], [15, 16, 17, 18, 19, 20, 21, 22]):
            with self.subTest(inner=inner):
                self.assertEqual(_via_land_options({}, inner), [])
                self.assertEqual(_via_land_options({"unusedInnerLayers": []}, inner), [])
                selected = _via_land_options({"unusedInnerLayers": inner[::-1]}, inner)
                self.assertEqual(str(selected[0][0]), "start_end_only")
                self.assertEqual(str(selected[0][1]), "yes")

    def test_invalid_and_partial_masks_do_not_create_a_via_mode(self):
        for mask, message in (([15], "partial"), ([99], "inactive"), ([1, 2], "inactive"),
                              ([15, 15], "duplicate"), ([15, "16"], "requires a list"),
                              ([True], "requires a list"), (None, "requires a list")):
            with self.subTest(mask=mask), self.assertRaisesRegex(Epro2Error, message):
                _via_land_options({"unusedInnerLayers": mask}, [15, 16])
        self.assertEqual(_via_land_options({"unusedInnerLayers": []}, []), [])
        with self.assertRaisesRegex(Epro2Error, "inactive"):
            _via_land_options({"unusedInnerLayers": [15]}, [])

    @unittest.skipUnless(os.getenv("JLC_TEST_ORIGINAL_KICAD"), "original KiCad is opt-in")
    def test_hidden_lands_survive_native_save_and_keep_only_barrel_contact(self):
        cli = Path(os.environ["JLC_TEST_ORIGINAL_KICAD"])
        python = cli.with_name("python.exe")
        if not python.is_file():
            self.skipTest("original Windows KiCad bundled Python is needed for connectivity")
        with TemporaryDirectory() as tmp:
            project = Path(tmp)
            pcb = project / "project.kicad_pcb"
            (project / "project.kicad_pro").write_text("{}", encoding="utf8")
            option, = _via_land_options({"unusedInnerLayers": [15, 16]}, [15, 16])
            for start, expected in ((10.25, False), (10.17, True)):
                with self.subTest(start=start):
                    pcb.write_text(f"""(kicad_pcb (version 20260101) (generator pcbnew)
 (general (thickness 1.6)) (paper "A4")
 (layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal)
         (2 "B.Cu" signal) (25 "Edge.Cuts" user))
 (gr_rect (start 0 0) (end 20 20) (stroke (width 0.05) (type solid)) (fill no) (layer "Edge.Cuts"))
 (segment (start 10 10) (end 8 10) (width 0.2) (layer "F.Cu") (net "N"))
 (segment (start 10 10) (end 8 10) (width 0.2) (layer "B.Cu") (net "N"))
 (segment (start {start} 10) (end 12 10) (width 0.1) (layer "In1.Cu") (net "N"))
 (via (at 10 10) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "N")
      ({option[0]} {option[1]}))
)""", encoding="utf8")
                    work = project / f"case-{start}"
                    runner = KiCadRunner(cli, work)
                    self.assertEqual(runner.run(["version"], project, "version").stdout.strip(), "10.0.6")
                    runner.drc(project, "save", refill=True, save_board=True, parity=False)
                    raw = runner.drc(project, "reopen", parity=False)
                    self.assertNotIn("annular_width", {e["type"] for e in raw["violations"]})
                    via, = nodes(read(pcb), "via")
                    self.assertEqual(str(value(via, "start_end_only")), "yes")
                    self.assertEqual(value(via, "drill"), .3)
                    rendered = work / "gerbers"
                    rendered.mkdir()
                    runner.run(["pcb", "export", "gerbers", "--layers", "F.Cu,In1.Cu,In2.Cu,B.Cu",
                                "-o", str(rendered) + "/", pcb.name], project, "export")
                    plot = {p.suffix.lower(): [obj for obj in GerberFile.open(p).objects
                            if isinstance(obj, Flash) and (obj.converted(MM).x, obj.converted(MM).y) == (10, -10)]
                            for p in rendered.iterdir() if p.suffix.lower() in (".gtl", ".gbl", ".g1", ".g2")}
                    self.assertEqual({k: len(v) for k, v in plot.items()}, {".gtl": 1, ".gbl": 1, ".g1": 0, ".g2": 0})
                    program = """import json, sys, pcbnew as p
b=p.LoadBoard(sys.argv[1])
c=b.GetConnectivity()
c.Build(b)
v=next(x for x in b.GetTracks() if x.Type()==p.PCB_VIA_T)
print(json.dumps([bool(c.IsConnectedOnLayer(v,l)) for l in (p.F_Cu,p.In1_Cu,p.In2_Cu,p.B_Cu)]))"""
                    env = {**os.environ, "KICAD_CONFIG_HOME": str(work / "python-config")}
                    # Run-Tests.cmd sets PYTHONHOME for the converter's Python.
                    # The original KiCad module needs its own bundled Python.
                    result = subprocess.run([str(python), "-E", "-B", "-X", "utf8", "-c", program, str(pcb)],
                                            capture_output=True, text=True, encoding="utf-8", env=env, timeout=30)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(result.stdout.strip().splitlines()[-1]), [True, expected, False, True])
