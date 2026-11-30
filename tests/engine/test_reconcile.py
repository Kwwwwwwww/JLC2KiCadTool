import json
import inspect
from pathlib import Path
import re
import tempfile
import unittest
from zipfile import ZIP_DEFLATED, ZipFile

from jlc2kicad_tool.source.epro_links import build_design_link_manifest
from jlc2kicad_tool.kicad.kicad_reconcile import (
    _normalize_project_footprint_id,
    _schematic_hierarchy_file_order,
    prune_footprint_library,
    reconcile_kicad_design,
)


OLD_SYMBOL_UUID = "11111111-1111-4111-8111-111111111111"
OLD_BOARD_UUID = "22222222-2222-4222-8222-222222222222"


def _write_linked_epro(path: Path, u_reference: str = "U1") -> Path:
    project = {
        "boards": {"Main": {"schematic": "sch-1", "pcb": "pcb-1"}},
        "schematics": {"sch-1": {"name": "Main"}},
        "pcbs": {"pcb-1": "Main"},
    }
    schematic_rows = [
        ["COMPONENT", "sch-r1", "R.1", 0, 0, 0, 0, {}, 0],
        ["ATTR", "a1", "sch-r1", "Device", "dev-r", 0],
        ["ATTR", "a2", "sch-r1", "Designator", "R1", 0],
        ["ATTR", "a3", "sch-r1", "Unique ID", "gge1", 0],
        ["COMPONENT", "sch-u1", "U.1", 0, 0, 0, 0, {}, 0],
        ["ATTR", "a4", "sch-u1", "Device", "dev-u", 0],
        ["ATTR", "a5", "sch-u1", "Designator", u_reference, 0],
        ["ATTR", "a6", "sch-u1", "Unique ID", "gge2", 0],
    ]
    pcb_rows = [
        ["COMPONENT", "pcb-r1", 0, 1, 0, 0, 0, {"Unique ID": "gge1"}, 0],
        ["ATTR", "b1", 0, "pcb-r1", 3, 0, 0, "Device", "dev-r"],
        ["ATTR", "b2", 0, "pcb-r1", 3, 0, 0, "Designator", "R1"],
        ["ATTR", "b3", 0, "pcb-r1", 3, 0, 0, "Footprint", "fp-through"],
        ["COMPONENT", "pcb-u1", 0, 1, 0, 0, 0, {"Unique ID": "gge2"}, 0],
        ["ATTR", "b4", 0, "pcb-u1", 3, 0, 0, "Device", "dev-u"],
        ["ATTR", "b5", 0, "pcb-u1", 3, 0, 0, "Designator", u_reference],
        ["ATTR", "b6", 0, "pcb-u1", 3, 0, 0, "Footprint", "fp-u"],
    ]
    with ZipFile(path, "w", ZIP_DEFLATED) as archive:
        archive.writestr("project.json", json.dumps(project))
        archive.writestr(
            "SHEET/sch-1/1.esch",
            "\n".join(json.dumps(row) for row in schematic_rows),
        )
        archive.writestr(
            "PCB/pcb-1.epcb",
            "\n".join(json.dumps(row) for row in pcb_rows),
        )
    return path


def _write_multi_unit_epro(path: Path) -> Path:
    project = {
        "boards": {"Main": {"schematic": "sch-multi", "pcb": "pcb-multi"}},
        "schematics": {"sch-multi": {"name": "Main"}},
        "pcbs": {"pcb-multi": "Main"},
    }
    schematic_rows = [
        ["COMPONENT", "unit-a", "MCU.A", 0, 0, 0, 0, {}, 0],
        ["ATTR", "a1", "unit-a", "Device", "dev-mcu", 0],
        ["ATTR", "a2", "unit-a", "Designator", "U34", 0],
        ["ATTR", "a3", "unit-a", "Unique ID", "gge34", 0],
        ["COMPONENT", "unit-b", "MCU.B", 0, 0, 0, 0, {}, 0],
        ["ATTR", "a4", "unit-b", "Device", "dev-mcu", 0],
        ["ATTR", "a5", "unit-b", "Designator", "U34", 0],
        ["ATTR", "a6", "unit-b", "Unique ID", "gge34", 0],
    ]
    pcb_rows = [
        [
            "COMPONENT",
            "pcb-u34",
            0,
            1,
            0,
            0,
            0,
            {"Unique ID": "gge34", "Channel ID": "$1unit-a"},
            0,
        ],
        ["ATTR", "b1", 0, "pcb-u34", 3, 0, 0, "Device", "dev-mcu"],
        ["ATTR", "b2", 0, "pcb-u34", 3, 0, 0, "Designator", "U34"],
        ["ATTR", "b3", 0, "pcb-u34", 3, 0, 0, "Footprint", "mcu-board"],
    ]
    with ZipFile(path, "w", ZIP_DEFLATED) as archive:
        archive.writestr("project.json", json.dumps(project))
        archive.writestr(
            "SHEET/sch-multi/1.esch",
            "\n".join(json.dumps(row) for row in schematic_rows),
        )
        archive.writestr(
            "PCB/pcb-multi.epcb",
            "\n".join(json.dumps(row) for row in pcb_rows),
        )
    return path


def _write_schematic_only_epro(path: Path) -> Path:
    project = {
        "boards": {"Main": {"schematic": "sch-only", "pcb": "pcb-only"}},
        "schematics": {"sch-only": {"name": "Main"}},
        "pcbs": {"pcb-only": "Main"},
    }
    schematic_rows = []
    for index, reference in enumerate(("R1", "R2", "R3"), start=1):
        object_id = f"sch-r{index}"
        schematic_rows.extend(
            [
                ["COMPONENT", object_id, "R.1", 0, 0, 0, 0, {}, 0],
                ["ATTR", f"a{index}-1", object_id, "Designator", reference, 0],
                ["ATTR", f"a{index}-2", object_id, "Unique ID", f"gge{index}", 0],
            ]
        )
    pcb_rows = [
        ["COMPONENT", "pcb-r1", 0, 1, 0, 0, 0, {"Unique ID": "gge1"}, 0],
        ["ATTR", "b1", 0, "pcb-r1", 3, 0, 0, "Designator", "R1"],
        ["ATTR", "b2", 0, "pcb-r1", 3, 0, 0, "Footprint", "r0402"],
    ]
    with ZipFile(path, "w", ZIP_DEFLATED) as archive:
        archive.writestr("project.json", json.dumps(project))
        archive.writestr(
            "SHEET/sch-only/1.esch",
            "\n".join(json.dumps(row) for row in schematic_rows),
        )
        archive.writestr(
            "PCB/pcb-only.epcb",
            "\n".join(json.dumps(row) for row in pcb_rows),
        )
    return path


def _write_schematic_only_kicad_files(output: Path) -> Path:
    output.mkdir(parents=True)
    symbols = []
    for index, (reference, value) in enumerate(
        (("R1", "10k"), ("R2", "0 0402 /NI"), ("R3", "10k")),
        start=1,
    ):
        symbols.append(
            f"""\t(symbol
\t\t(lib_id "test:R")
\t\t(exclude_from_sim no)
\t\t(in_bom yes)
\t\t(on_board yes)
\t\t(in_pos_files yes)
\t\t(dnp no)
\t\t(uuid "{index}0000000-0000-4000-8000-000000000001")
\t\t(property "Reference" "{reference}")
\t\t(property "Value" "{value}")
\t\t(property "Footprint" "project-easyedapro:R0402")
\t\t(pin "1" (uuid "{index}0000000-0000-4000-8000-000000000002"))
\t)
"""
        )
    (output / "project.kicad_sch").write_text(
        "(kicad_sch\n\t(version 20260101)\n" + "".join(symbols) + ")\n",
        encoding="utf-8",
    )
    (output / "project.kicad_pcb").write_text(
        """(kicad_pcb
\t(version 20260101)
\t(footprint "project-easyedapro:R0402"
\t\t(uuid "40000000-0000-4000-8000-000000000001")
\t\t(property "Reference" "R1")
\t\t(pad "1" smd rect (uuid "40000000-0000-4000-8000-000000000002"))
\t)
)
""",
        encoding="utf-8",
    )
    library = output / "project-easyedapro.pretty"
    library.mkdir()
    (library / "R0402.kicad_mod").write_text(
        '(footprint "R0402" (layer "F.Cu"))\n',
        encoding="utf-8",
    )
    return library


def _write_kicad_files(output: Path, u_reference: str = "U1") -> Path:
    output.mkdir(parents=True)
    (output / "project.kicad_sch").write_text(
        f"""(kicad_sch
\t(version 20260101)
\t(uuid "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
\t(symbol
\t\t(lib_id "test:R")
\t\t(exclude_from_sim no)
\t\t(in_bom yes)
\t\t(on_board yes)
\t\t(in_pos_files yes)
\t\t(dnp no)
\t\t(uuid "{OLD_SYMBOL_UUID}")
\t\t(property "Reference" "R1")
\t\t(property "Value" "R")
\t\t(property "Footprint" "project-easyedapro:R0805")
\t\t(pin "1" (uuid "33333333-3333-4333-8333-333333333333"))
\t\t(pin "2" (uuid "44444444-4444-4444-8444-444444444444"))
\t\t(instances
\t\t\t(project "project"
\t\t\t\t(path "/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
\t\t\t\t\t(reference "R1")
\t\t\t\t\t(unit 1)
\t\t\t\t)
\t\t\t)
\t\t)
\t)
\t(symbol
\t\t(lib_id "test:U")
\t\t(exclude_from_sim no)
\t\t(in_bom yes)
\t\t(on_board yes)
\t\t(in_pos_files yes)
\t\t(dnp no)
\t\t(uuid "55555555-5555-4555-8555-555555555555")
\t\t(property "Reference" "{u_reference}")
\t\t(property "Value" "U")
\t\t(property "Footprint" "project-easyedapro:")
\t\t(pin "1" (uuid "66666666-6666-4666-8666-666666666666"))
\t\t(instances
\t\t\t(project "project"
\t\t\t\t(path "/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
\t\t\t\t\t(reference "{u_reference}")
\t\t\t\t\t(unit 1)
\t\t\t\t)
\t\t\t)
\t\t)
\t)
\t(symbol
\t\t(lib_id "test:Sort")
\t\t(exclude_from_sim no)
\t\t(in_bom yes)
\t\t(on_board yes)
\t\t(in_pos_files yes)
\t\t(dnp no)
\t\t(uuid "99999999-9999-4999-8999-999999999999")
\t\t(property "Reference" "U?")
\t\t(property "Value" "Sort_Symbol")
\t\t(property "Footprint" "project-easyedapro:")
\t\t(pin "1" (uuid "99999999-9999-4999-8999-999999999998"))
\t)
\t(symbol
\t\t(lib_id "power:+5V")
\t\t(exclude_from_sim no)
\t\t(in_bom yes)
\t\t(on_board yes)
\t\t(in_pos_files yes)
\t\t(dnp no)
\t\t(uuid "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")
\t\t(property "Reference" "#PWR?")
\t\t(property "Value" "+5V")
\t\t(property "Footprint" "")
\t\t(pin "1" (uuid "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeef"))
\t\t(instances
\t\t\t(project "project"
\t\t\t\t(path "/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
\t\t\t\t\t(reference "#PWR?")
\t\t\t\t\t(unit 1)
\t\t\t\t)
\t\t\t)
\t\t)
\t)
)
""",
        encoding="utf-8",
    )
    (output / "project.kicad_pcb").write_text(
        f"""(kicad_pcb
\t(version 20260101)
\t(footprint "project-easyedapro:TH*Board"
\t\t(uuid "{OLD_BOARD_UUID}")
\t\t(property "Reference" "R1")
\t\t(pad "1" thru_hole circle (uuid "77777777-7777-4777-8777-777777777777"))
\t\t(pad "2" thru_hole circle (uuid "88888888-8888-4888-8888-888888888888"))
\t)
\t(footprint "project-easyedapro:U_Board"
\t\t(uuid "{OLD_BOARD_UUID}")
\t\t(property "Reference" "{u_reference}")
\t\t(pad "1" thru_hole circle (uuid "77777777-7777-4777-8777-777777777777"))
\t)
)
""",
        encoding="utf-8",
    )
    library = output / "project-easyedapro.pretty"
    library.mkdir()
    (library / "TH_Board.kicad_mod").write_text(
        '(footprint "TH*Board" (layer "F.Cu"))\n', encoding="utf-8"
    )
    (library / "U_Board.kicad_mod").write_text(
        '(footprint "U_Board" (layer "F.Cu"))\n', encoding="utf-8"
    )
    (library / "R0805.kicad_mod").write_text(
        '(footprint "R0805" (layer "F.Cu"))\n', encoding="utf-8"
    )
    return library


def _write_multi_unit_kicad_files(output: Path) -> Path:
    output.mkdir(parents=True)
    (output / "project.kicad_sch").write_text(
        """(kicad_sch
\t(version 20260101)
\t(uuid "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
)
""",
        encoding="utf-8",
    )
    (output / "1_MCU.kicad_sch").write_text(
        """(kicad_sch
\t(version 20260101)
\t(uuid "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
\t(symbol
\t\t(lib_id "test:MCU")
\t\t(unit 1)
\t\t(uuid "10000000-0000-4000-8000-000000000001")
\t\t(property "Reference" "U34")
\t\t(property "Footprint" "project-easyedapro:WRONG")
\t\t(pin "1" (uuid "10000000-0000-4000-8000-000000000002"))
\t\t(instances
\t\t\t(project "project"
\t\t\t\t(path "/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa/bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
\t\t\t\t\t(reference "U34")
\t\t\t\t\t(unit 1)
\t\t\t\t)
\t\t\t)
\t\t)
\t)
\t(symbol
\t\t(lib_id "test:MCU")
\t\t(unit 2)
\t\t(uuid "20000000-0000-4000-8000-000000000001")
\t\t(property "Reference" "U34")
\t\t(property "Footprint" "project-easyedapro:WRONG")
\t\t(pin "2" (uuid "20000000-0000-4000-8000-000000000002"))
\t\t(instances
\t\t\t(project "project"
\t\t\t\t(path "/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa/bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
\t\t\t\t\t(reference "U34")
\t\t\t\t\t(unit 2)
\t\t\t\t)
\t\t\t)
\t\t)
\t)
)
""",
        encoding="utf-8",
    )
    (output / "project.kicad_pcb").write_text(
        """(kicad_pcb
\t(version 20260101)
\t(footprint "project-easyedapro:mcu-board"
\t\t(uuid "30000000-0000-4000-8000-000000000001")
\t\t(property "Reference" "U34")
\t\t(pad "1" thru_hole circle (uuid "30000000-0000-4000-8000-000000000002"))
\t\t(pad "2" thru_hole circle (uuid "30000000-0000-4000-8000-000000000003"))
\t)
)
""",
        encoding="utf-8",
    )
    library = output / "project-easyedapro.pretty"
    library.mkdir()
    (library / "MCU-Board.kicad_mod").write_text(
        '(footprint "MCU-Board" (layer "F.Cu"))\n', encoding="utf-8"
    )
    return library


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = _write_linked_epro(self.root / "sample.epro")

    def tearDown(self):
        self.temp.cleanup()

    def test_build_manifest_pairs_by_epro_unique_id(self):
        result = build_design_link_manifest(self.source, "sch-1", "pcb-1")
        self.assertEqual(len(result["pairs"]), 2)
        self.assertEqual({item["match_method"] for item in result["pairs"]}, {"unique_id"})
        self.assertEqual(
            {item["designator"] for item in result["pairs"]},
            {"R1", "U1"},
        )

    def test_reconcile_orchestrator_remains_bounded(self):
        source_lines = inspect.getsource(reconcile_kicad_design).splitlines()
        self.assertLessEqual(
            len(source_lines),
            120,
            "关联主流程应只编排阶段，具体修复必须进入有边界的阶段函数",
        )

    def test_hierarchy_order_uses_natural_page_order(self):
        output = self.root / "hierarchy-order"
        output.mkdir()
        (output / "project.kicad_sch").write_text(
            """(kicad_sch
\t(version 20260101)
\t(uuid "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
\t(sheet
\t\t(property "Sheetfile" "10_Tenth.kicad_sch")
\t\t(instances (project "project" (path "/a" (page "10"))))
\t)
\t(sheet
\t\t(property "Sheetfile" "2_Second.kicad_sch")
\t\t(instances (project "project" (path "/b" (page "2"))))
\t)
)
""",
            encoding="utf-8",
        )
        for name in ("10_Tenth.kicad_sch", "2_Second.kicad_sch"):
            (output / name).write_text(
                '(kicad_sch (version 20260101))\n',
                encoding="utf-8",
            )

        order = _schematic_hierarchy_file_order(output)

        self.assertLess(
            order[(output / "2_Second.kicad_sch").resolve()],
            order[(output / "10_Tenth.kicad_sch").resolve()],
        )

    def test_normalizes_easyedapro_import_library_alias(self):
        catalog = {
            "by_stem": {"R0402": Path("R0402.kicad_mod")},
            "by_stem_casefold": {"r0402": ["R0402"]},
            "by_internal": {"R0402": ["R0402"]},
            "by_internal_casefold": {"r0402": ["R0402"]},
        }

        normalized, method = _normalize_project_footprint_id(
            "contest-name-easyedapro:R0402",
            catalog,
        )

        self.assertEqual(normalized, "project-easyedapro:R0402")
        self.assertEqual(method, "library_alias")

    def test_reconcile_preserves_board_footprint_and_repairs_uuids(self):
        output = self.root / "output"
        library = _write_kicad_files(output)
        result = reconcile_kicad_design(
            self.source,
            {"schematic_id": "sch-1", "pcb_id": "pcb-1"},
            output,
            library,
        )

        schematic = (output / "project.kicad_sch").read_text(encoding="utf-8")
        board = (output / "project.kicad_pcb").read_text(encoding="utf-8")
        self.assertIn(
            '(property "Footprint" "project-easyedapro:TH_Board")',
            schematic,
        )
        self.assertIn(
            '(property "Footprint" "project-easyedapro:U_Board")',
            schematic,
        )
        self.assertIn('(footprint "project-easyedapro:TH_Board"', board)

        schematic_r1 = re.search(
            r'\(symbol.*?\(property "Reference" "R1".*?\n\t\)',
            schematic,
            re.DOTALL,
        )
        board_r1 = re.search(
            r'\(footprint "project-easyedapro:TH_Board".*?\n\t\)',
            board,
            re.DOTALL,
        )
        self.assertIsNotNone(schematic_r1)
        self.assertIsNotNone(board_r1)
        schematic_uuid = re.search(r'\(uuid "([^"]+)"\)', schematic_r1.group(0)).group(1)
        board_uuid = re.search(r'\(uuid "([^"]+)"\)', board_r1.group(0)).group(1)
        self.assertNotEqual(schematic_uuid, board_uuid)
        self.assertIn(f'(path "/{schematic_uuid}")', board_r1.group(0))
        self.assertEqual(
            result["validation"]["board_schematic_links"]["linked_footprints"],
            2,
        )
        self.assertEqual(
            result["validation"]["board_schematic_links"]["duplicate_link_paths"],
            [],
        )
        self.assertEqual(
            result["validation"]["pcb_uuid_uniqueness"]["duplicate_uuid_groups"],
            0,
        )

        sort_symbol = re.search(
            r'\(symbol.*?\(property "Value" "Sort_Symbol".*?\n\t\)',
            schematic,
            re.DOTALL,
        ).group(0)
        self.assertIn('(property "Reference" "#SHORT0001")', sort_symbol)
        self.assertIn("(on_board no)", sort_symbol)
        self.assertIn("(in_bom no)", sort_symbol)
        self.assertIn("(in_pos_files no)", sort_symbol)
        self.assertIn("(dnp yes)", sort_symbol)
        self.assertEqual(result["counts"]["non_physical_exclusion_instances"], 1)
        self.assertIn('(property "Reference" "#PWR0001")', schematic)
        self.assertNotIn('(property "Reference" "#PWR?")', schematic)
        power_symbol = re.search(
            r'\(symbol.*?\(property "Reference" "#PWR0001".*?\n\t\)',
            schematic,
            re.DOTALL,
        ).group(0)
        self.assertIn('(property "Footprint" "")', power_symbol)
        self.assertIn("(on_board no)", power_symbol)
        self.assertIn("(in_bom no)", power_symbol)
        self.assertIn("(in_pos_files no)", power_symbol)
        self.assertIn("(dnp no)", power_symbol)
        self.assertEqual(result["counts"]["power_symbols_annotated"], 1)
        self.assertEqual(result["counts"]["power_symbols_normalized"], 1)

        pruning = prune_footprint_library(library, result["used_project_footprints"])
        self.assertEqual(pruning["kept_count"], 2)
        self.assertEqual(pruning["removed"], ["R0805.kicad_mod"])
        self.assertEqual(
            (library / "TH_Board.kicad_mod").read_text(encoding="utf-8").splitlines()[0],
            '(footprint "TH_Board" (layer "F.Cu"))',
        )

    def test_reconcile_links_one_multi_unit_symbol_to_one_board_footprint(self):
        source = _write_multi_unit_epro(self.root / "multi.epro")
        output = self.root / "multi-output"
        library = _write_multi_unit_kicad_files(output)
        result = reconcile_kicad_design(
            source,
            {"schematic_id": "sch-multi", "pcb_id": "pcb-multi"},
            output,
            library,
        )

        schematic = (output / "1_MCU.kicad_sch").read_text(encoding="utf-8")
        board = (output / "project.kicad_pcb").read_text(encoding="utf-8")
        symbol_uuids = re.findall(
            r'\(symbol.*?\(uuid "([^"]+)".*?\(property "Reference" "U34"',
            schematic,
            re.DOTALL,
        )
        board_uuid = re.search(
            r'\(footprint.*?\(uuid "([^"]+)".*?\(property "Reference" "U34"',
            board,
            re.DOTALL,
        ).group(1)

        self.assertEqual(result["counts"]["repaired_pairs"], 1)
        self.assertEqual(result["counts"]["repaired_schematic_units"], 2)
        self.assertEqual(result["pairs"][0]["match_method"], "multi_unit_unique_id")
        self.assertEqual(len(symbol_uuids), 2)
        self.assertEqual(len(set(symbol_uuids)), 2)
        self.assertNotIn(board_uuid, symbol_uuids)
        linked_symbol_uuid = next(
            item["final_schematic_uuid"]
            for item in result["pairs"][0]["schematic_units"]
            if item["linked_to_pcb"]
        )
        self.assertEqual(
            result["pairs"][0]["board_link_path"],
            f"/bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb/{linked_symbol_uuid}",
        )
        self.assertIn(
            f'(path "/bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb/{linked_symbol_uuid}")',
            board,
        )
        self.assertEqual(
            schematic.count(
                '(property "Footprint" "project-easyedapro:MCU-Board")'
            ),
            2,
        )

    def test_excludes_only_explicit_ni_symbol_absent_from_source_pcb(self):
        source = _write_schematic_only_epro(self.root / "schematic-only.epro")
        output = self.root / "schematic-only-output"
        library = _write_schematic_only_kicad_files(output)

        result = reconcile_kicad_design(
            source,
            {"schematic_id": "sch-only", "pcb_id": "pcb-only"},
            output,
            library,
        )

        schematic = (output / "project.kicad_sch").read_text(encoding="utf-8")
        r2 = re.search(
            r'\(symbol.*?\(property "Reference" "R2".*?\n\t\)',
            schematic,
            re.DOTALL,
        ).group(0)
        r3 = re.search(
            r'\(symbol.*?\(property "Reference" "R3".*?\n\t\)',
            schematic,
            re.DOTALL,
        ).group(0)
        self.assertIn("(on_board no)", r2)
        self.assertIn("(in_pos_files no)", r2)
        self.assertIn("(dnp yes)", r2)
        self.assertIn("(on_board yes)", r3)
        self.assertIn("(dnp no)", r3)
        self.assertEqual(
            result["counts"]["schematic_only_excluded_from_board"],
            1,
        )
        self.assertEqual(
            [item["reference"] for item in result["schematic_only_exclusions"]],
            ["R2"],
        )

    def test_quarantines_electrical_pin_pad_mismatch_without_losing_footprint(self):
        output = self.root / "mismatch-output"
        library = _write_kicad_files(output)
        schematic_path = output / "project.kicad_sch"
        schematic = schematic_path.read_text(encoding="utf-8")
        schematic = schematic.replace(
            '(pin "1" (uuid "66666666-6666-4666-8666-666666666666"))',
            '(pin "2" (uuid "66666666-6666-4666-8666-666666666666"))',
        )
        schematic_path.write_text(schematic, encoding="utf-8")

        result = reconcile_kicad_design(
            self.source,
            {"schematic_id": "sch-1", "pcb_id": "pcb-1"},
            output,
            library,
        )

        schematic = schematic_path.read_text(encoding="utf-8")
        board = (output / "project.kicad_pcb").read_text(encoding="utf-8")
        u1_symbol = re.search(
            r'\(symbol.*?\(property "Reference" "U1".*?\n\t\)',
            schematic,
            re.DOTALL,
        ).group(0)
        u1_footprint = re.search(
            r'\(footprint "project-easyedapro:U_Board".*?\n\t\)',
            board,
            re.DOTALL,
        ).group(0)

        self.assertIn(
            '(property "Footprint" "project-easyedapro:U_Board")',
            u1_symbol,
        )
        self.assertIn("(on_board no)", u1_symbol)
        self.assertIn("(in_bom yes)", u1_symbol)
        self.assertIn("(dnp no)", u1_symbol)
        self.assertIn("(attr board_only)", u1_footprint)
        self.assertNotIn("(path ", u1_footprint)
        self.assertEqual(result["counts"]["quarantined_physical_pairs"], 1)
        self.assertEqual(
            result["quarantined_physical_pairs"][0]["reference"],
            "U1",
        )

    def test_quarantines_non_electrical_nc_pin_difference(self):
        output = self.root / "nc-output"
        library = _write_kicad_files(output)
        schematic_path = output / "project.kicad_sch"
        schematic = schematic_path.read_text(encoding="utf-8")
        schematic = schematic.replace(
            '(pin "1" (uuid "66666666-6666-4666-8666-666666666666"))',
            '(pin "NC1" (uuid "66666666-6666-4666-8666-666666666666"))',
        )
        schematic_path.write_text(schematic, encoding="utf-8")
        board_path = output / "project.kicad_pcb"
        board = board_path.read_text(encoding="utf-8")
        board = board.replace(
            """(footprint "project-easyedapro:U_Board"
\t\t(uuid "22222222-2222-4222-8222-222222222222")
\t\t(property "Reference" "U1")
\t\t(pad "1" thru_hole circle""",
            """(footprint "project-easyedapro:U_Board"
\t\t(uuid "22222222-2222-4222-8222-222222222222")
\t\t(property "Reference" "U1")
\t\t(pad "NC2" thru_hole circle""",
        )
        board_path.write_text(board, encoding="utf-8")

        result = reconcile_kicad_design(
            self.source,
            {"schematic_id": "sch-1", "pcb_id": "pcb-1"},
            output,
            library,
        )

        board = board_path.read_text(encoding="utf-8")
        u1_pair = next(item for item in result["pairs"] if item["reference"] == "U1")
        u1_footprint = re.search(
            r'\(footprint "project-easyedapro:U_Board".*?\n\t\)',
            board,
            re.DOTALL,
        ).group(0)
        self.assertEqual(
            u1_pair["association_status"],
            "board_only_pin_pad_mismatch",
        )
        self.assertFalse(u1_pair["board_link_path"])
        self.assertNotIn("(path ", u1_footprint)
        self.assertIn("(attr board_only)", u1_footprint)
        self.assertEqual(result["counts"]["quarantined_physical_pairs"], 1)

    def test_normalizes_unannotated_physical_reference_on_both_sides(self):
        source = _write_linked_epro(
            self.root / "unannotated.epro",
            u_reference="HDMI",
        )
        output = self.root / "unannotated-output"
        library = _write_kicad_files(output, u_reference="HDMI")

        result = reconcile_kicad_design(
            source,
            {"schematic_id": "sch-1", "pcb_id": "pcb-1"},
            output,
            library,
        )

        schematic = (output / "project.kicad_sch").read_text(encoding="utf-8")
        board = (output / "project.kicad_pcb").read_text(encoding="utf-8")
        self.assertIn('(property "Reference" "HDMI1")', schematic)
        self.assertIn('(reference "HDMI1")', schematic)
        self.assertIn('(property "Reference" "HDMI1")', board)
        self.assertNotIn('(property "Reference" "HDMI")', schematic)
        self.assertNotIn('(property "Reference" "HDMI")', board)
        self.assertEqual(
            result["normalized_physical_references"],
            [{"source_reference": "HDMI", "final_reference": "HDMI1"}],
        )
        self.assertEqual(result["counts"]["physical_references_normalized"], 1)

    def test_normalized_reference_avoids_case_insensitive_collision(self):
        source = _write_linked_epro(
            self.root / "collision.epro",
            u_reference="r",
        )
        output = self.root / "collision-output"
        library = _write_kicad_files(output, u_reference="r")

        result = reconcile_kicad_design(
            source,
            {"schematic_id": "sch-1", "pcb_id": "pcb-1"},
            output,
            library,
        )

        self.assertEqual(
            result["normalized_physical_references"],
            [{"source_reference": "r", "final_reference": "r2"}],
        )

    def test_excludes_short_symbol_by_library_id_and_clears_footprint(self):
        output = self.root / "short-symbol-output"
        library = _write_kicad_files(output)
        schematic_path = output / "project.kicad_sch"
        schematic = schematic_path.read_text(encoding="utf-8")
        schematic = schematic.replace(
            '(lib_id "test:Sort")',
            '(lib_id "project-easyedapro:Short-Symbol")',
        ).replace(
            '(property "Value" "Sort_Symbol")',
            '(property "Value" "")',
        )
        schematic_path.write_text(schematic, encoding="utf-8")

        result = reconcile_kicad_design(
            self.source,
            {"schematic_id": "sch-1", "pcb_id": "pcb-1"},
            output,
            library,
        )

        schematic = schematic_path.read_text(encoding="utf-8")
        short_symbol = re.search(
            r'\(symbol.*?\(lib_id "project-easyedapro:Short-Symbol".*?\n\t\)',
            schematic,
            re.DOTALL,
        ).group(0)
        self.assertIn('(property "Reference" "#SHORT0001")', short_symbol)
        self.assertIn('(property "Footprint" "")', short_symbol)
        self.assertIn("(on_board no)", short_symbol)
        self.assertEqual(result["counts"]["non_physical_exclusion_instances"], 1)


if __name__ == "__main__":
    unittest.main()
