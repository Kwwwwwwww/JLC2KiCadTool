from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from jlc2kicad_tool.source.epro import EproError
from jlc2kicad_tool.source.epro_preprocess import fix_epcb, prepare_epro
from jlc2kicad_tool.native.backend import CommandResult


class PreprocessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def archive(self, entries):
        source = self.root / "source.epro"
        with ZipFile(source, "w") as z:
            for name, data in entries.items():
                z.writestr(name, data)
        return source

    def test_newlines_source_and_binary_are_preserved(self):
        source = self.archive({"project.json": "{}", "SHEET/a/1.esch": b'["TEXT","literal\\r\\n"]\r\n["HEAD",{}]\r',
                               "BLOB/a.bin": b'\xff\r\n\0', "INSTANCE/a.eins": b'["DOCTYPE","INSTANCE"]\r\n'})
        digest = sha256(source.read_bytes()).hexdigest()
        dest = self.root / "prepared.epro"
        prepare_epro(source, dest)
        self.assertEqual(sha256(source.read_bytes()).hexdigest(), digest)
        with ZipFile(dest) as z:
            self.assertEqual(z.read("BLOB/a.bin"), b'\xff\r\n\0')
            self.assertEqual(z.read("SHEET/a/1.esch"), b'["TEXT","literal\\r\\n"]\n["HEAD",{}]\n')
            self.assertNotIn(b'\r', z.read("INSTANCE/a.eins"))

    def test_rule_flattening_keeps_decimal_digits(self):
        text = '["RULE","3","width",1,["mil",{"1":[4.1234567890123456789,5,6]}]]\n'
        text += '["RULE","1","clearance",1,["mil",{"1":[[4.5],[5,6]]}]]\n'
        fixed, report = fix_epcb(text)
        rows = [json.loads(line, parse_float=Decimal) for line in fixed.splitlines()]
        self.assertEqual(rows[0][4], ["mil", Decimal("4.1234567890123456789"), 5, 6])
        self.assertEqual(rows[1][4], ["mil", [[Decimal("4.5")], [5, 6]]])
        self.assertEqual(len(report["flattened_rules"]), 2)
        self.assertEqual(fix_epcb(fixed)[0], fixed)

    def test_ambiguous_and_unknown_rules_preserved_with_diagnostics(self):
        for rule in (["RULE", "3", "w", 1, ["mil", {"1": [1, 2, 3], "2": [2, 3, 4]}]],
                     ["RULE", "99", "unknown", 1, ["mil", {"1": [1, 2, 3]}]],
                     ["RULE", "3", "bad", 1, ["mil", {"1": [1, "bad", 3]}]]):
            text = json.dumps(rule) + "\n"
            fixed, report = fix_epcb(text)
            self.assertEqual(fixed, text)
            self.assertEqual(len(report["diagnostics"]), 1)
            self.assertFalse(report["flattened_rules"])

    def test_nets_inserted_before_use_all_supported_fields_no_duplicates(self):
        records = [["DOCTYPE", "PCB"], ["HEAD", {}], ["NET", "existing"]]
        kinds = ("VIA", "LINE", "ARC", "POLY", "FILL", "POUR", "PAD", "PAD_NET")
        records += [[kind, "id", 0, kind.lower()] for kind in kinds]
        records += [["TEARDROP", "id", "tear"], ["LINE", "id2", 0, "existing"], ["VIA", "id3", 0, ""]]
        fixed, report = fix_epcb("\n".join(map(json.dumps, records)))
        rows = [json.loads(x) for x in fixed.splitlines()]
        self.assertEqual(len(report["inserted_nets"]), 9)
        self.assertEqual(rows[2], ["NET", "via"])
        self.assertEqual(sum(r == ["NET", "existing"] for r in rows), 1)
        self.assertEqual([r for r in rows if r[0] != "NET"], [r for r in records if r[0] != "NET"])
        self.assertEqual(fix_epcb(fixed)[0], fixed)
        self.assertFalse(fix_epcb(fixed)[1]["inserted_nets"])

    def test_invalid_records_rejected(self):
        for text in ('["VIA","id"]', '["LINE","id",0,null]', '{"type":"VIA"}', 'broken'):
            with self.assertRaises(EproError):
                fix_epcb(text)

    def test_v3_and_overwrite_rejected(self):
        source = self.archive({"project.json": "{}", "project2.json": "{}"})
        with self.assertRaises(EproError):
            prepare_epro(source, self.root / "out.epro")
        with self.assertRaises(EproError):
            prepare_epro(source, source)
        self.assertFalse((self.root / "out.epro").exists())





if __name__ == "__main__":
    unittest.main()
