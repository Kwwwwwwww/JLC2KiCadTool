from pathlib import Path
import re
import tempfile
import unittest

from jlc2kicad_tool.conversion.schematic.schematic_symbol_coherence import (
    repair_schematic_symbol_coherence,
)


def _definition(name: str, value: str, pin_name: str) -> str:
    return f'''		(symbol "project-easyedapro:{name}"
			(property "Reference" "U" (at 0 0 0))
			(property "Value" "{value}" (at 0 0 0))
			(symbol "{name}_1_0"
				(pin unspecified line
					(at 0 0 0)
					(length 2.54)
					(name "{pin_name}")
					(number "1")
				)
			)
		)
'''


def _schematic(name: str, value: str, pin_name: str, reference: str) -> str:
    return f'''(kicad_sch
	(version 20260101)
	(uuid "00000000-0000-4000-8000-000000000001")
	(lib_symbols
{_definition(name, value, pin_name)}	)
	(symbol
		(lib_id "project-easyedapro:{name}")
		(at 10 10 0)
		(unit 1)
		(uuid "00000000-0000-4000-8000-000000000002")
		(property "Reference" "{reference}" (at 10 10 0))
		(property "Value" "{value}" (at 10 10 0))
	)
)
'''


def _library(name: str, value: str, pin_name: str) -> str:
    definition = _definition(name, value, pin_name).replace(
        '\t\t(symbol "project-easyedapro:',
        '\t(symbol "',
        1,
    )
    definition = "\n".join(
        line[1:] if line.startswith("\t\t") else line
        for line in definition.splitlines()
    ) + "\n"
    return f'''(kicad_symbol_lib
	(version 20260101)
	(generator kicad_symbol_editor)
{definition})
'''


class SchematicSymbolCoherenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.output = Path(self.temp.name)
        self.library = self.output / "project-easyedapro.kicad_sym"

    def tearDown(self):
        self.temp.cleanup()

    def test_same_name_different_definitions_get_stable_variants(self):
        first = self.output / "one.kicad_sch"
        second = self.output / "two.kicad_sch"
        first.write_text(
            _schematic("Power-VCC", "VCC", "VCC", "#PWR01"),
            encoding="utf-8",
        )
        second.write_text(
            _schematic("Power-VCC", "VDD", "VDD", "#PWR02"),
            encoding="utf-8",
        )
        self.library.write_text(
            _library("Power-VCC", "OLD", "OLD"),
            encoding="utf-8",
        )

        result = repair_schematic_symbol_coherence(self.output, self.library)

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["counts"]["split_logical_names"], 1)
        self.assertEqual(result["counts"]["variant_definitions"], 2)
        variants = [item["variant_name"] for item in result["variants"]]
        self.assertEqual(len(set(variants)), 2)
        self.assertTrue(all(re.fullmatch(r"Power-VCC__v_[0-9a-f]{12}", x) for x in variants))
        combined = first.read_text(encoding="utf-8") + second.read_text(
            encoding="utf-8"
        )
        self.assertNotIn('lib_id "project-easyedapro:Power-VCC"', combined)
        library_text = self.library.read_text(encoding="utf-8")
        self.assertEqual(
            len(re.findall(r'^\t\(symbol "Power-VCC__v_', library_text, re.MULTILINE)),
            2,
        )
        self.assertEqual(result["counts"]["verification_mismatches"], 0)

        repeated = repair_schematic_symbol_coherence(self.output, self.library)
        self.assertEqual(repeated["status"], "success")
        self.assertEqual(repeated["counts"]["instance_lib_ids_rewritten"], 0)
        self.assertEqual(
            [item["variant_name"] for item in repeated["variants"]],
            variants,
        )

    def test_external_library_is_rebuilt_from_embedded_definition(self):
        schematic = self.output / "project.kicad_sch"
        schematic.write_text(
            _schematic("R", "10k", "1", "R1"),
            encoding="utf-8",
        )
        self.library.write_text(_library("R", "1k", "1"), encoding="utf-8")

        result = repair_schematic_symbol_coherence(self.output, self.library)
        library_text = self.library.read_text(encoding="utf-8")

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["counts"]["variant_definitions"], 1)
        self.assertIn('(property "Value" "10k"', library_text)
        self.assertNotIn('(property "Value" "1k"', library_text)
        self.assertEqual(result["counts"]["verification_mismatches"], 0)


if __name__ == "__main__":
    unittest.main()
