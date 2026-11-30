import json
import tempfile
import unittest
from pathlib import Path

from jlc2kicad_tool.settings import TOOL_ROOT, configure_environment

configure_environment(Path("/nonexistent/bin/kicad-cli.exe"))

from jlc2kicad_tool.cli import build_parser  # noqa: E402
from jlc2kicad_tool.verify.kicad_drc import counts, findings  # noqa: E402
from jlc2kicad_tool.project.project_files import design_assets  # noqa: E402


class PipelineTests(unittest.TestCase):
    def test_tool_root_holds_config(self):
        self.assertTrue((TOOL_ROOT / "config" / "workspace.json").is_file())
        self.assertTrue((TOOL_ROOT / "config" / "acceptance-policy.global.json").is_file())


    def test_counts_keep_every_raw_finding(self):
        raw = {"violations": [
            {"type": "clearance", "severity": "error", "description": "x (rule 'R' ...)",
             "items": [{"uuid": "a"}, {"uuid": "b"}]},
            {"type": "silk_overlap", "severity": "warning", "description": "", "items": [{"uuid": "c"}]}],
            "unconnected_items": []}
        result = counts(raw)
        self.assertEqual(len(findings(raw)), 2)
        self.assertEqual(result["error"]["raw"], 1)
        self.assertEqual(result["warning"]["by_type"], {"silk_overlap": 1})


if __name__ == "__main__":
    unittest.main()
