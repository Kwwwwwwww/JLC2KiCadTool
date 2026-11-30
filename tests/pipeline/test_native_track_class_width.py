"""Stock KiCad routing preference after editing only the project net class."""
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest


def probe(board_file):
    import pcbnew
    import wx

    wx.DisableAsserts()
    wx.Log.SetActiveTarget(wx.LogStderr())
    board = pcbnew.LoadBoard(str(board_file))
    results = {}
    for name in ("RAIL", "SIG"):
        track = pcbnew.PCB_TRACK(board)
        track.SetLayer(pcbnew.F_Cu)
        track.SetNet(board.FindNet(name))
        board.Add(track)
        # The router queries a dummy segment when starting a new track.
        values = []
        for width in (0, 400000):
            track.SetWidth(width)
            values.append(pcbnew.MessageTextFromMinOptMax(
                pcbnew.pcbIUScale, pcbnew.EDA_UNITS_MM, track.GetWidthConstraint()))
        results[name] = values
    print(json.dumps(results))


@unittest.skipUnless(os.getenv("JLC_TEST_ORIGINAL_KICAD"), "original KiCad is opt-in")
class NativeTrackClassTest(unittest.TestCase):
    def test_native_rule_preference_follows_edit(self):
        from jlc2kicad_tool.native.backend import run_kicad

        cli = Path(os.environ["JLC_TEST_ORIGINAL_KICAD"])
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            board = folder / "project.kicad_pcb"
            board.write_text(
                '(kicad_pcb (version 20260206) (generator pcbnew) (general (thickness 1.6)) '
                '(paper "A4") (layers (0 "F.Cu" signal) (2 "B.Cu" signal)) '
                '(segment (start 1 1) (end 2 1) (width 0.4) (layer "F.Cu") (net "RAIL")) '
                '(segment (start 1 3) (end 2 3) (width 0.4) (layer "F.Cu") (net "SIG")))')
            board.with_suffix(".kicad_dru").write_text(
                '(version 1)\n(rule "hard bounds" (condition "A.Width > 0mm") '
                '(constraint track_width (min 0.087630mm) (max 2.541269mm)))')
            for width in (.381, .4064):
                settings = {"meta": {"version": 4}, "classes": [
                    {"name": "Default", "track_width": .12192},
                    {"name": "Supply", "priority": 0, "track_width": width}],
                    "netclass_assignments": {"RAIL": ["Supply"]}}
                board.with_suffix(".kicad_pro").write_text(json.dumps({"net_settings": settings}))
                result = run_kicad(cli.with_name("python.exe"), ["-X", "utf8", str(Path(__file__).resolve()),
                                      str(board)], folder, folder / "runtime", timeout=60)
                self.assertEqual(result.exit_code, 0, result.stderr)
                data = json.loads(next(line for line in result.stdout.splitlines() if line.startswith("{")))
                for name, expected in (("RAIL", width), ("SIG", .12192)):
                    for value in data[name]:
                        self.assertIn(f"opt {expected:.4f} mm", value)


if __name__ == "__main__":
    probe(Path(sys.argv[1]))
