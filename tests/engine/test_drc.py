import json
from pathlib import Path
import tempfile
import unittest

from jlc2kicad_tool.conversion.rules.drc import convert_epro_drc
from _fixture import write_drc_sample_epro


class DrcConversionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = write_drc_sample_epro(self.root / "sample.epro")

    def tearDown(self):
        self.temp.cleanup()

    def test_converts_high_confidence_defaults_and_selectors(self):
        output = self.root / "output"
        result = convert_epro_drc(self.source, "pcb-1", output)
        text = (output / "project.kicad_dru").read_text(encoding="utf-8")

        self.assertEqual(result["status"], "success")
        self.assertNotIn("(constraint clearance (min 6mil))", text)
        self.assertEqual(result['matrix_cells'][0]['reason'],'unverified_matrix_layout_or_display_unit')
        self.assertIn("(constraint hole_to_hole (min 7mil))", text)
        self.assertIn(
            "(constraint track_width (min 5mil) (opt 10mil) (max 100mil))",
            text,
        )
        self.assertIn(
            "(constraint via_diameter (min 18mil) (opt 20mil) (max 40mil))",
            text,
        )
        self.assertIn(
            "(constraint hole_size (min 10mil) (opt 12mil) (max 20mil))",
            text,
        )
        self.assertIn("(constraint diff_pair_gap (min 6mil) (opt 7mil) (max 10mil))", text)
        self.assertIn("(constraint length (min 450mil) (max 650mil))", text)
        self.assertIn("A.NetName == 'USB_P'", text)
        self.assertIn("A.NetName == 'USB_N'", text)

    def test_reports_deliberately_skipped_low_confidence_rules(self):
        output = self.root / "output"
        convert_epro_drc(self.source, "pcb-1", output)
        report = json.loads(
            (output / "drc-conversion-report.json").read_text(encoding="utf-8")
        )
        reasons = {item["reason"] for item in report["skipped"]}

        self.assertIn("unsupported_rule_type", reasons)
        self.assertIn("unsupported_or_empty_selector", reasons)
        self.assertIn("clearance_matrix_selector_not_converted", reasons)
        self.assertGreater(report["generated_rule_count"], 0)
        self.assertEqual(report["source_counts"]["nets"], 3)
        audit={item["rule_type"]:item for item in report["mapping_audit"]}
        self.assertEqual(audit["1"]["source_value"], ["mil", [[6,8],[8,10]]])
        self.assertEqual(audit["9"]["source_value"], {"expansion":3})
        self.assertIsNone(audit["9"]["target_setting"])
        self.assertEqual(audit["9"]["status"], "skipped")
        self.assertTrue(audit["9"]["basis"])


if __name__ == "__main__":
    unittest.main()
