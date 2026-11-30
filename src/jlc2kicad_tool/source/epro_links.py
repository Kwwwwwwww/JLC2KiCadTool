from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
from typing import Any
from zipfile import BadZipFile, ZipFile


@dataclass(frozen=True)
class SourceComponent:
    domain: str
    source_file: str
    object_id: str
    component_name: str
    designator: str
    unique_id: str
    device_id: str
    footprint_id: str
    channel_id: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value)


def _json_rows(archive: ZipFile, name: str) -> list[list[Any]]:
    rows: list[list[Any]] = []
    for line in archive.read(name).decode("utf-8", errors="replace").splitlines():
        if not line.startswith("["):
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, list) and value:
            rows.append(value)
    return rows


def _schematic_components(archive: ZipFile, schematic_id: str) -> list[SourceComponent]:
    prefix = f"SHEET/{schematic_id}/"
    names = [
        name
        for name in archive.namelist()
        if name.replace("\\", "/").startswith(prefix) and name.lower().endswith(".esch")
    ]
    components: list[SourceComponent] = []
    for name in sorted(names):
        rows = _json_rows(archive, name)
        component_rows = {
            _text(row[1]): row
            for row in rows
            if row[0] == "COMPONENT" and len(row) > 1 and row[1] is not None
        }
        attributes: dict[str, dict[str, str]] = defaultdict(dict)
        for row in rows:
            if row[0] != "ATTR" or len(row) < 5:
                continue
            owner = _text(row[2])
            if owner not in component_rows:
                continue
            attributes[owner][_text(row[3])] = _text(row[4])

        for object_id in component_rows:
            attrs = attributes.get(object_id, {})
            component_row = component_rows[object_id]
            components.append(
                SourceComponent(
                    domain="schematic",
                    source_file=name.replace("\\", "/"),
                    object_id=object_id,
                    component_name=_text(component_row[2]) if len(component_row) > 2 else "",
                    designator=attrs.get("Designator", ""),
                    unique_id=attrs.get("Unique ID", ""),
                    device_id=attrs.get("Device", ""),
                    footprint_id=attrs.get("Footprint", ""),
                    channel_id=attrs.get("Channel ID", ""),
                )
            )
    return components


def _pcb_components(archive: ZipFile, pcb_id: str) -> list[SourceComponent]:
    normalized = {name.replace("\\", "/"): name for name in archive.namelist()}
    wanted = f"PCB/{pcb_id}.epcb"
    name = normalized.get(wanted)
    if name is None:
        return []

    rows = _json_rows(archive, name)
    component_rows = {
        _text(row[1]): row
        for row in rows
        if row[0] == "COMPONENT" and len(row) > 1 and row[1] is not None
    }
    attributes: dict[str, dict[str, str]] = defaultdict(dict)
    known_keys = {
        "Channel ID",
        "Designator",
        "Device",
        "Footprint",
        "Group ID",
        "Reuse Block",
        "Unique ID",
        "Value",
    }

    for object_id, row in component_rows.items():
        for value in row:
            if isinstance(value, dict):
                for key, item in value.items():
                    attributes[object_id][_text(key)] = _text(item)

    for row in rows:
        if row[0] != "ATTR" or len(row) < 5:
            continue
        owner = _text(row[3])
        if owner not in component_rows:
            continue
        for index, value in enumerate(row[:-1]):
            key = _text(value)
            if key in known_keys:
                attributes[owner][key] = _text(row[index + 1])
                break

    components: list[SourceComponent] = []
    for object_id in component_rows:
        attrs = attributes.get(object_id, {})
        components.append(
            SourceComponent(
                domain="pcb",
                source_file=wanted,
                object_id=object_id,
                component_name=_text(component_rows[object_id][2])
                if len(component_rows[object_id]) > 2
                else "",
                designator=attrs.get("Designator", ""),
                unique_id=attrs.get("Unique ID", ""),
                device_id=attrs.get("Device", ""),
                footprint_id=attrs.get("Footprint", ""),
                channel_id=attrs.get("Channel ID", ""),
            )
        )
    return components


def _unique_index(
    components: list[SourceComponent],
    attribute: str,
) -> tuple[dict[str, SourceComponent], list[str]]:
    grouped: dict[str, list[SourceComponent]] = defaultdict(list)
    for component in components:
        value = getattr(component, attribute)
        if value:
            grouped[value].append(component)
    unique = {key: values[0] for key, values in grouped.items() if len(values) == 1}
    duplicates = sorted(key for key, values in grouped.items() if len(values) > 1)
    return unique, duplicates


def _groups(
    components: list[SourceComponent],
    attribute: str,
) -> dict[str, list[SourceComponent]]:
    grouped: dict[str, list[SourceComponent]] = defaultdict(list)
    for component in components:
        value = getattr(component, attribute)
        if value:
            grouped[value].append(component)
    return dict(grouped)


def _channel_schematic_component(
    pcb_item: SourceComponent,
    schematic: list[SourceComponent],
) -> SourceComponent | None:
    channel = pcb_item.channel_id.removeprefix("$")
    if not channel:
        return None
    for item in schematic:
        sheet = Path(item.source_file).stem
        if f"{sheet}{item.object_id}" == channel:
            return item
    return None


def _next_reference(base: str, used: set[str]) -> str:
    match = re.fullmatch(r"(.*?)(\d+)", base)
    if match and match.group(1):
        prefix = match.group(1)
        number = int(match.group(2)) + 1
        candidate = f"{prefix}{number}"
        while candidate.casefold() in used:
            number += 1
            candidate = f"{prefix}{number}"
        return candidate
    suffix = 2
    candidate = f"{base}_{suffix}"
    while candidate.casefold() in used:
        suffix += 1
        candidate = f"{base}_{suffix}"
    return candidate


def _canonicalize_pair_references(
    pairs: list[dict[str, Any]],
    schematic: list[SourceComponent],
    pcb: list[SourceComponent],
) -> list[dict[str, str]]:
    used = {
        item.designator.casefold()
        for item in [*schematic, *pcb]
        if item.designator
    }
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for pair in pairs:
        grouped[str(pair["designator"])].append(pair)

    rewrites: list[dict[str, str]] = []
    for base, items in grouped.items():
        if len(items) < 2:
            continue
        for pair in items[1:]:
            replacement = _next_reference(base, used)
            used.add(replacement.casefold())
            pair["source_designator"] = base
            pair["designator"] = replacement
            rewrites.append(
                {
                    "source_designator": base,
                    "canonical_designator": replacement,
                    "schematic_object_id": str(pair["schematic"]["object_id"]),
                    "pcb_object_id": str(pair["pcb"]["object_id"]),
                }
            )
    return rewrites


def build_design_link_manifest(
    path: str | Path,
    schematic_id: str,
    pcb_id: str,
) -> dict[str, Any]:
    source = Path(path).expanduser().resolve()
    try:
        with ZipFile(source) as archive:
            schematic = _schematic_components(archive, schematic_id)
            pcb = _pcb_components(archive, pcb_id)
    except BadZipFile as exc:
        raise ValueError(f"不是有效的 EPRO/ZIP 文件: {source}") from exc

    sch_unique, duplicate_sch_unique = _unique_index(schematic, "unique_id")
    pcb_unique, duplicate_pcb_unique = _unique_index(pcb, "unique_id")
    sch_ref, duplicate_sch_refs = _unique_index(schematic, "designator")
    pcb_ref, duplicate_pcb_refs = _unique_index(pcb, "designator")
    sch_unique_groups = _groups(schematic, "unique_id")
    pcb_unique_groups = _groups(pcb, "unique_id")
    sch_reference_groups = _groups(schematic, "designator")

    pairs: list[dict[str, Any]] = []
    paired_schematic: set[str] = set()
    paired_pcb: set[str] = set()

    for unique_id in sorted(set(sch_unique_groups) & set(pcb_unique_groups)):
        schematic_items = sch_unique_groups[unique_id]
        pcb_items = pcb_unique_groups[unique_id]
        if len(schematic_items) != 1:
            continue
        sch_item = schematic_items[0]
        pcb_item = next(
            (item for item in pcb_items if item.object_id not in paired_pcb),
            None,
        )
        if pcb_item is None:
            continue
        pairs.append(
            {
                "match_method": "unique_id",
                "match_key": unique_id,
                "designator": sch_item.designator or pcb_item.designator,
                "schematic": sch_item.to_dict(),
                "pcb": pcb_item.to_dict(),
            }
        )
        paired_schematic.add(sch_item.object_id)
        paired_pcb.add(pcb_item.object_id)

    for pcb_item in pcb:
        if pcb_item.object_id in paired_pcb:
            continue
        sch_item = _channel_schematic_component(pcb_item, schematic)
        if sch_item is None or sch_item.object_id in paired_schematic:
            continue
        # Repeated schematic references are normally units of one physical
        # component.  Leave those entries for the multi-unit matcher instead
        # of letting an arbitrary channel consume one unit first.
        if len(sch_reference_groups.get(sch_item.designator, [])) > 1:
            continue
        pairs.append(
            {
                "match_method": "channel_id",
                "match_key": pcb_item.channel_id,
                "designator": sch_item.designator or pcb_item.designator,
                "schematic": sch_item.to_dict(),
                "pcb": pcb_item.to_dict(),
            }
        )
        paired_schematic.add(sch_item.object_id)
        paired_pcb.add(pcb_item.object_id)

    for designator in sorted(set(sch_ref) & set(pcb_ref)):
        sch_item = sch_ref[designator]
        pcb_item = pcb_ref[designator]
        if sch_item.object_id in paired_schematic or pcb_item.object_id in paired_pcb:
            continue
        pairs.append(
            {
                "match_method": "reference",
                "match_key": designator,
                "designator": designator,
                "schematic": sch_item.to_dict(),
                "pcb": pcb_item.to_dict(),
            }
        )
        paired_schematic.add(sch_item.object_id)
        paired_pcb.add(pcb_item.object_id)

    schematic_order = {
        item.object_id: index for index, item in enumerate(schematic)
    }
    pairs.sort(
        key=lambda item: (
            schematic_order.get(str(item["schematic"]["object_id"]), 10**9),
            str(item["pcb"]["object_id"]),
        )
    )
    reference_rewrites = _canonicalize_pair_references(pairs, schematic, pcb)

    return {
        "schema": "jlc2kicad-epro-link-manifest/v1",
        "source": str(source),
        "schematic_id": schematic_id,
        "pcb_id": pcb_id,
        "schematic_components": [item.to_dict() for item in schematic],
        "pcb_components": [item.to_dict() for item in pcb],
        "pairs": pairs,
        "reference_rewrites": reference_rewrites,
        "schematic_only": [
            item.to_dict() for item in schematic if item.object_id not in paired_schematic
        ],
        "pcb_only": [item.to_dict() for item in pcb if item.object_id not in paired_pcb],
        "duplicates": {
            "schematic_unique_ids": duplicate_sch_unique,
            "pcb_unique_ids": duplicate_pcb_unique,
            "schematic_references": duplicate_sch_refs,
            "pcb_references": duplicate_pcb_refs,
        },
    }
