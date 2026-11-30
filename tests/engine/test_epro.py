from pathlib import Path
import json
import tempfile
import unittest
from zipfile import ZIP_DEFLATED, ZipFile

from jlc2kicad_tool.source.epro import EproError, inspect_epro, safe_name, select_designs
from _fixture import write_sample_epro


class EproInspectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.sample = write_sample_epro(Path(cls.temp.name) / "sample.epro")
        cls.inspection = inspect_epro(cls.sample)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_real_sample_structure(self):
        self.assertGreater(self.inspection["size_bytes"], 0)
        self.assertEqual(self.inspection["design_count"], 3)
        self.assertEqual(len(self.inspection["unpaired_pcbs"]), 1)
        self.assertEqual(self.inspection["designs"][0]["name"], "主板")
        self.assertEqual(self.inspection["designs"][0]["pcb_id"], "pcb-1")

    def test_select_by_index_and_name(self):
        by_index = select_designs(self.inspection, "2", False)
        by_name = select_designs(self.inspection, "控制板", False)
        self.assertEqual(by_index, by_name)

    def test_ambiguous_selection_fails_loudly(self):
        with self.assertRaises(EproError):
            select_designs(self.inspection, None, False)

    def test_safe_windows_name(self):
        self.assertEqual(safe_name('a:b/c*?"d'), "a_b_c_d")

    def test_pcb_only_is_convertible_but_invalid_links_are_not(self):
        path = Path(self.temp.name) / "incomplete.epro"
        project = {
            "boards": {
                "完整": {"schematic": "sch-1", "pcb": "pcb-1"},
                "仅PCB": {"schematic": "", "pcb": "pcb-only"},
                "空占位": {"schematic": "", "pcb": ""},
                "坏关联": {"schematic": "missing", "pcb": "pcb-1"},
            },
            "schematics": {"sch-1": {"name": "完整"}},
            "pcbs": {"pcb-1": "完整", "pcb-only": "仅PCB"},
        }
        with ZipFile(path, "w", ZIP_DEFLATED) as archive:
            archive.writestr("project.json", json.dumps(project, ensure_ascii=False))

        inspection = inspect_epro(path)

        self.assertEqual(inspection["design_count"], 2)
        self.assertEqual(inspection["designs"][1]["schematic_id"], "")
        self.assertEqual(len(inspection["incomplete_boards"]), 2)
        self.assertEqual(
            inspection["incomplete_boards"][0]["reasons"],
            ["missing_pcb_id"],
        )
        self.assertEqual(
            inspection["unpaired_pcbs"],
            [],
        )


if __name__ == "__main__":
    unittest.main()
