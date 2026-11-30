from __future__ import annotations

from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
from typing import Any
from zipfile import BadZipFile, ZipFile


class EproError(ValueError):
    """Raised when an EPRO archive is missing or malformed."""


@dataclass(frozen=True)
class Design:
    index: int
    name: str
    schematic_id: str
    schematic_name: str
    pcb_id: str
    pcb_name: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _read_project_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise EproError(f"EPRO 文件不存在: {path}")

    try:
        with ZipFile(path) as archive:
            names = {name.replace("\\", "/"): name for name in archive.namelist()}
            entry = names.get("project.json")
            if entry is None:
                raise EproError("EPRO 中缺少 project.json")
            with archive.open(entry) as stream:
                return json.load(stream)
    except BadZipFile as exc:
        raise EproError(f"不是有效的 EPRO/ZIP 文件: {path}") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise EproError(f"project.json 无法解析: {exc}") from exc


def inspect_epro(path: str | Path) -> dict[str, Any]:
    source = Path(path).expanduser().resolve()
    project = _read_project_json(source)
    boards = project.get("boards") or {}
    schematics = project.get("schematics") or {}
    pcbs = project.get("pcbs") or {}

    designs: list[Design] = []
    paired_pcbs: set[str] = set()

    incomplete_boards: list[dict[str, Any]] = []
    for index, (name, pair) in enumerate(boards.items(), start=1):
        schematic_id = str((pair or {}).get("schematic") or "")
        pcb_id = str((pair or {}).get("pcb") or "")
        schematic = schematics.get(schematic_id) or {}
        reasons: list[str] = []
        if schematic_id and schematic_id not in schematics:
            reasons.append("unknown_schematic_id")
        if not pcb_id:
            reasons.append("missing_pcb_id")
        elif pcb_id not in pcbs:
            reasons.append("unknown_pcb_id")
        if reasons:
            incomplete_boards.append(
                {
                    "index": index,
                    "name": str(name),
                    "schematic_id": schematic_id,
                    "pcb_id": pcb_id,
                    "reasons": reasons,
                }
            )
            continue
        designs.append(
            Design(
                index=index,
                name=str(name),
                schematic_id=schematic_id,
                schematic_name=str(schematic.get("name") or ""),
                pcb_id=pcb_id,
                pcb_name=str(pcbs.get(pcb_id) or ""),
            )
        )
        if pcb_id:
            paired_pcbs.add(pcb_id)

    unpaired_pcbs = [
        {"pcb_id": str(pcb_id), "pcb_name": str(name)}
        for pcb_id, name in pcbs.items()
        if pcb_id not in paired_pcbs
    ]
    # Orphan PCBs and PCB-only boards use convert_design too. A dangling
    # schematic reference is not silently downgraded to a PCB-only design.
    referenced_pcbs = {str((pair or {}).get("pcb") or "") for pair in boards.values()}
    for item in unpaired_pcbs:
        if item["pcb_id"] not in referenced_pcbs:
            designs.append(Design(
                index=max([len(boards), *(d.index for d in designs)]) + 1,
                name=item["pcb_name"] or item["pcb_id"],
                schematic_id="", schematic_name="",
                pcb_id=item["pcb_id"], pcb_name=item["pcb_name"],
            ))

    digest = sha256(source.read_bytes()).hexdigest()
    return {
        "schema": "jlc2kicad-epro-inspection/v1",
        "source": str(source),
        "size_bytes": source.stat().st_size,
        "sha256": digest,
        "design_count": len(designs),
        "designs": [design.to_dict() for design in designs],
        "incomplete_boards": incomplete_boards,
        "unpaired_pcbs": unpaired_pcbs,
        "symbol_count": len(project.get("symbols") or {}),
        "footprint_count": len(project.get("footprints") or {}),
        "device_count": len(project.get("devices") or {}),
    }


def select_designs(inspection: dict[str, Any], selector: str | None, all_designs: bool) -> list[dict[str, Any]]:
    designs = list(inspection["designs"])
    if all_designs:
        return designs
    if not selector:
        raise EproError("多设计 EPRO 必须指定 --design <序号或名称>，或使用 --all")

    if selector.isdigit():
        index = int(selector)
        matches = [item for item in designs if item["index"] == index]
    else:
        matches = [item for item in designs if item["name"] == selector]

    if not matches:
        available = ", ".join(f'{item["index"]}:{item["name"]}' for item in designs)
        raise EproError(f"未找到设计 {selector!r}；可选项: {available}")
    return matches


def safe_name(value: str, fallback: str = "design") -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", value).strip(" .")
    return cleaned[:96] or fallback
