import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from jlc2kicad_tool.audit.shadow_ir import _json, _write_json_tables


class ShadowTableWriterTest(unittest.TestCase):
    def test_canonical_tables_and_escaped_values(self):
        report = {"rules": {"线\\\"": {"values": [1.0, "A\nB", True, None], "empty": {}}},
                  "meta": ["纸", "\\"], "counts": {"rules": 1}, "empty_table": {}, "version": 1,
                  "numeric_index": {10: "a", 2: "b"}}
        with TemporaryDirectory() as folder:
            path = Path(folder) / "shadow.json"
            _write_json_tables(path, report)
            self.assertEqual(path.read_bytes(), (_json(report) + os.linesep).encode("utf8"))

    def test_incomplete_table_keeps_previous_report(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "shadow.json"
            path.write_bytes(b"previous report")
            with self.assertRaises(TypeError):
                _write_json_tables(path, {"a": {"ok": 1}, "z": {"bad": object()}})
            self.assertEqual(path.read_bytes(), b"previous report")
            self.assertEqual(list(path.parent.iterdir()), [path])
