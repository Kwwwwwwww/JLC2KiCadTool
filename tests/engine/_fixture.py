import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile


def write_sample_epro(path: Path) -> Path:
    project = {
        "boards": {
            "主板": {"schematic": "sch-1", "pcb": "pcb-1"},
            "控制板": {"schematic": "sch-2", "pcb": "pcb-2"},
        },
        "schematics": {
            "sch-1": {"name": "主板原理图"},
            "sch-2": {"name": "控制板原理图"},
        },
        "pcbs": {"pcb-1": "主板PCB", "pcb-2": "控制板PCB", "pcb-extra": "未配对PCB"},
        "symbols": {"sym-1": "S1"},
        "footprints": {"fp-1": "F1"},
        "devices": {"dev-1": "D1"},
    }
    with ZipFile(path, "w", ZIP_DEFLATED) as archive:
        archive.writestr("project.json", json.dumps(project, ensure_ascii=False))
    return path


def write_drc_sample_epro(path: Path) -> Path:
    project = {
        "boards": {"DRC测试板": {"schematic": "sch-1", "pcb": "pcb-1"}},
        "schematics": {"sch-1": {"name": "DRC测试板"}},
        "pcbs": {"pcb-1": "DRC测试板"},
    }
    records = [
        ["NET", "USB_P", "HighSpeed", None, 1, "DP_USB", 1, "BUS"],
        ["NET", "USB_N", "HighSpeed", None, 1, "DP_USB", 0, "BUS"],
        ["NET", "VCC", "Power", None, 1, None, 0, None],
        ["RULE", "1", "defaultClear", 1, ["mil", [[6, 8], [8, 10]]]],
        [
            "RULE",
            "2",
            "otherClear",
            1,
            {"holeClearance": 7, "deviceClearance": 4, "thru2SmdClearance": 5},
        ],
        ["RULE", "3", "defaultTrack", 1, ["mil", 5, 10, 100]],
        ["RULE", "3", "highSpeedTrack", 0, ["mil", 8, 12, 80]],
        [
            "RULE",
            "5",
            "defaultVia",
            1,
            {
                "minRadius": 9,
                "defRadius": 10,
                "maxRadius": 20,
                "minInner": 5,
                "defInner": 6,
                "maxInner": 10,
            },
        ],
        ["RULE", "10", "defaultDiff", 1, ["mil", 4, 5, 8, 6, 7, 10, 12]],
        ["RULE", "10", "usbDiff", 0, ["mil", 4, 5, 8, 5, 6, 9]],
        ["RULE", "11", "busLength", 0, {"netLenMin": 450, "netLenMax": 650}],
        ["RULE", "9", "maskRule", 1, {"expansion": 3}],
        ["RULE_SELECTOR", ["NET_CLASS", "HighSpeed"], 2, {"3": "highSpeedTrack"}],
        ["RULE_SELECTOR", ["DIFF_PAIR", "DP_USB"], 1, {"10": "usbDiff"}],
        ["RULE_SELECTOR", ["EQ_LEN_GRP", "BUS"], 1, {"11": "busLength"}],
        ["RULE_SELECTOR", ["REGION", "region-1"], 1, {"3": "highSpeedTrack"}],
        [
            "RULE_SELECTOR",
            [["NET", "USB_P"], ["NET", "USB_N"]],
            1,
            {"1": "defaultClear"},
        ],
    ]
    pcb_text = "\n".join(
        json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        for record in records
    )
    with ZipFile(path, "w", ZIP_DEFLATED) as archive:
        archive.writestr("project.json", json.dumps(project, ensure_ascii=False))
        archive.writestr("PCB/pcb-1.epcb", pcb_text + "\n")
    return path
