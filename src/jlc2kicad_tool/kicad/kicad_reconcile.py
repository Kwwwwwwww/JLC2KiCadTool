# 根据源关联清单对齐生成工程的原理图符号、PCB 封装及本地库身份。
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
import re
from typing import Any, Iterable
from uuid import NAMESPACE_URL, UUID, uuid5

from ..source.epro_links import build_design_link_manifest
from .kicad_sexpr import (
    INSTANCE_REFERENCE_PATTERN,
    NodeRange,
    REFERENCE_PATTERN,
    natural_key,
    reference as _reference,
    replace_nodes as _replace_nodes,
    top_level_nodes as _top_level_nodes,
)


UUID_PATTERN = re.compile(
    r'(\(uuid ")([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-'
    r'[0-9a-fA-F]{4}-[0-9a-fA-F]{12})(")'
)
VALUE_PATTERN = re.compile(r'^\s*\(property "Value" "([^"]*)"', re.MULTILINE)
SHEETFILE_PROPERTY_PATTERN = re.compile(
    r'^\s*\(property "Sheetfile" "([^"]*)"',
    re.MULTILINE,
)
SHEET_PAGE_PATTERN = re.compile(r'^\s*\(page "([^"]*)"', re.MULTILINE)
FOOTPRINT_PROPERTY_PATTERN = re.compile(
    r'^(\s*\(property "Footprint" ")[^"]*(")', re.MULTILINE
)
BOARD_FOOTPRINT_PATTERN = re.compile(r'^(\s*\(footprint ")([^"]*)(")', re.MULTILINE)
BOARD_PATH_PATTERN = re.compile(r'^(\s*)\(path "([^"]*)"\)', re.MULTILINE)
BOARD_ATTR_PATTERN = re.compile(r'^(\s*\(attr)([^)]*)(\))', re.MULTILINE)
SCHEMATIC_PIN_PATTERN = re.compile(r'^\s*\(pin "([^"]+)"', re.MULTILINE)
BOARD_PAD_PATTERN = re.compile(r'^\s*\(pad "([^"]*)"', re.MULTILINE)
LIBRARY_FOOTPRINT_PATTERN = re.compile(r'^\s*\(footprint "([^"]*)"', re.MULTILINE)
UNIT_PATTERN = re.compile(r"^\s*\(unit\s+(\d+)\)", re.MULTILINE)
NOT_INSTALLED_VALUE_PATTERN = re.compile(r"/NI(?:\b|$)", re.IGNORECASE)
NON_PHYSICAL_VALUE_PATTERN = re.compile(r"^Sort_Symbol$", re.IGNORECASE)
NON_PHYSICAL_LIB_ID_PATTERN = re.compile(
    r"(?:^|:)Short-Symbol$",
    re.IGNORECASE,
)
LIB_ID_PATTERN = re.compile(r'^\s*\(lib_id "([^"]*)"', re.MULTILINE)
SYMBOL_INSTANCE_PATTERN = re.compile(
    r'\(path "([^"]+)"\s*\n\s*\(reference "([^"]+)"',
    re.MULTILINE,
)
NUMERIC_REFERENCE_SUFFIX_PATTERN = re.compile(r"\d$")

SchematicLocation = tuple[Path, NodeRange, str]


# 存放生成文件的节点范围、位号索引和图页上下文。
@dataclass
class GeneratedDesign:
    schematic_files: list[Path]
    schematic_file_lines: dict[Path, list[str]]
    schematic_locations: dict[str, list[SchematicLocation]]
    non_physical_locations: list[SchematicLocation]
    power_symbol_locations: list[SchematicLocation]
    used_power_references: set[str]
    root_schematic_uuid: str
    hierarchy_file_order: dict[Path, int]
    board_path: Path
    board_lines: list[str]
    board_nodes: list[NodeRange]
    board_locations: dict[str, list[NodeRange]]


# 记录待提交的文本替换及位号、标识和关联诊断。
@dataclass
class ReconcileJournal:
    schematic_replacements: dict[
        Path,
        list[tuple[NodeRange, str]],
    ] = field(default_factory=lambda: defaultdict(list))
    board_replacements: list[tuple[NodeRange, str]] = field(default_factory=list)
    pairs: list[dict[str, Any]] = field(default_factory=list)
    normalized_footprint_ids: list[dict[str, str]] = field(default_factory=list)
    incompatible: list[dict[str, Any]] = field(default_factory=list)
    quarantined_physical: list[dict[str, Any]] = field(default_factory=list)
    non_physical_exclusions: list[dict[str, Any]] = field(default_factory=list)
    annotated_power_symbols: list[dict[str, Any]] = field(default_factory=list)
    normalized_power_symbols: list[dict[str, Any]] = field(default_factory=list)
    normalized_physical_references: list[dict[str, str]] = field(
        default_factory=list
    )
    schematic_only_exclusions: list[dict[str, Any]] = field(default_factory=list)
    schematic_only_exclusion_errors: list[dict[str, Any]] = field(
        default_factory=list
    )
    used_footprints: set[str] = field(default_factory=set)

def _replace_symbol_reference(node: str, reference: str) -> tuple[str, str]:
    match = REFERENCE_PATTERN.search(node)
    old_reference = match.group(1) if match else ""
    if match:
        node = node[: match.start(1)] + reference + node[match.end(1) :]
    node = INSTANCE_REFERENCE_PATTERN.sub(
        lambda item: item.group(0).replace(
            f'"{item.group(1)}"',
            f'"{reference}"',
            1,
        ),
        node,
    )
    return node, old_reference


def _first_uuid(node: str) -> str:
    match = UUID_PATTERN.search(node)
    return match.group(2).lower() if match else ""


def _replace_node_uuids(
    node: str,
    parent_uuid: UUID,
    namespace: UUID,
    seed: str,
) -> tuple[str, int]:
    occurrence = 0

    def replace(match: re.Match[str]) -> str:
        nonlocal occurrence
        if occurrence == 0:
            value = parent_uuid
        else:
            value = uuid5(namespace, f"{seed}:child:{occurrence}")
        occurrence += 1
        return f'{match.group(1)}{value}{match.group(3)}'

    return UUID_PATTERN.sub(replace, node), occurrence


def _root_schematic_uuid(path: Path) -> str:
    if not path.is_file():
        return ""
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    nodes = _top_level_nodes(lines, "uuid")
    return _first_uuid(nodes[0].text) if nodes else ""


# 从原理图符号和图页上下文取得 KiCad 实例路径。
def _symbol_instance_path(
    node: str,
    reference: str,
    symbol_uuid: UUID,
    root_uuid: str,
) -> str:
    matches = SYMBOL_INSTANCE_PATTERN.findall(node)
    paths = [path for path, ref in matches if ref == reference]
    if not paths and len(matches) == 1:
        paths = [matches[0][0]]
    if not paths:
        return f"/{symbol_uuid}"

    parts = [part for part in paths[0].split("/") if part]
    if root_uuid and parts and parts[0].casefold() == root_uuid.casefold():
        parts.pop(0)
    parts.append(str(symbol_uuid))
    return "/" + "/".join(parts)


def _insert_board_field(node: str, field: str, after_tokens: tuple[str, ...]) -> str:
    lines = node.splitlines(keepends=True)
    insert_at: int | None = None
    indent = "\t\t"
    for token in after_tokens:
        ranges = _top_level_nodes(lines, token)
        if ranges:
            insert_at = ranges[-1].end
            match = re.match(r"^(\s*)", ranges[-1].text)
            if match:
                indent = match.group(1)
            break
    if insert_at is None:
        insert_at = 1
    lines.insert(insert_at, f"{indent}{field}\n")
    return "".join(lines)


def _set_board_path(node: str, path: str) -> tuple[str, bool]:
    match = BOARD_PATH_PATTERN.search(node)
    if match:
        changed = match.group(2) != path
        return BOARD_PATH_PATTERN.sub(
            lambda item: f'{item.group(1)}(path "{path}")',
            node,
            count=1,
        ), changed
    return _insert_board_field(
        node,
        f'(path "{path}")',
        ("property", "at", "uuid"),
    ), True


def _remove_board_path(node: str) -> tuple[str, bool]:
    match = BOARD_PATH_PATTERN.search(node)
    if not match:
        return node, False
    line_start = match.start()
    line_end = node.find("\n", match.end())
    if line_end < 0:
        line_end = match.end()
    else:
        line_end += 1
    return node[:line_start] + node[line_end:], True


def _mark_board_only(node: str) -> tuple[str, bool]:
    match = BOARD_ATTR_PATTERN.search(node)
    if match:
        tokens = match.group(2).split()
        if "board_only" in tokens:
            return node, False
        replacement = f"{match.group(1)}{match.group(2)} board_only{match.group(3)}"
        return node[: match.start()] + replacement + node[match.end() :], True
    return _insert_board_field(
        node,
        "(attr board_only)",
        ("path", "property", "at", "uuid"),
    ), True


def _replace_footprint_property(node: str, footprint_id: str) -> tuple[str, bool]:
    if not FOOTPRINT_PROPERTY_PATTERN.search(node):
        return node, False
    old = FOOTPRINT_PROPERTY_PATTERN.search(node)
    assert old is not None
    changed = old.group(0) != f'{old.group(1)}{footprint_id}{old.group(2)}'
    return FOOTPRINT_PROPERTY_PATTERN.sub(
        lambda match: f'{match.group(1)}{footprint_id}{match.group(2)}',
        node,
        count=1,
    ), changed


def _replace_board_footprint_id(node: str, footprint_id: str) -> tuple[str, bool]:
    match = BOARD_FOOTPRINT_PATTERN.search(node)
    if not match:
        return node, False
    changed = match.group(2) != footprint_id
    return BOARD_FOOTPRINT_PATTERN.sub(
        lambda item: f'{item.group(1)}{footprint_id}{item.group(3)}',
        node,
        count=1,
    ), changed


def _footprint_id(node: str, board: bool) -> str:
    pattern = BOARD_FOOTPRINT_PATTERN if board else FOOTPRINT_PROPERTY_PATTERN
    match = pattern.search(node)
    if not match:
        return ""
    return match.group(2) if board else match.group(0).split('"')[3]


def _value(node: str) -> str:
    match = VALUE_PATTERN.search(node)
    return match.group(1) if match else ""


def _replace_boolean_flag(node: str, name: str, value: str) -> tuple[str, bool, bool]:
    pattern = re.compile(
        rf"^(\s*\({re.escape(name)}\s+)(yes|no)(\))",
        re.MULTILINE,
    )
    match = pattern.search(node)
    if match is None:
        return node, False, False
    changed = match.group(2) != value
    return pattern.sub(
        lambda item: f"{item.group(1)}{value}{item.group(3)}",
        node,
        count=1,
    ), changed, True


def _exclude_schematic_symbol_from_board(
    node: str,
    *,
    remove_from_bom: bool = False,
    mark_dnp: bool = True,
) -> tuple[str, list[str], list[str]]:
    changed: list[str] = []
    missing: list[str] = []
    flags = [
        ("on_board", "no"),
        ("in_pos_files", "no"),
    ]
    if remove_from_bom:
        flags.append(("in_bom", "no"))
    if mark_dnp:
        flags.append(("dnp", "yes"))
    for name, value in flags:
        node, was_changed, was_found = _replace_boolean_flag(node, name, value)
        if not was_found:
            missing.append(name)
        elif was_changed:
            changed.append(name)
    return node, changed, missing


# 用引脚和焊盘编号检查符号与封装能否可靠关联。
def _pins_and_pads_compatible(
    symbol_node: str,
    footprint_node: str,
) -> tuple[bool, list[str], list[str]]:
    pins = sorted(set(SCHEMATIC_PIN_PATTERN.findall(symbol_node)))
    pads = sorted({item for item in BOARD_PAD_PATTERN.findall(footprint_node) if item})
    compatible = not pins or set(pins).issubset(set(pads))
    return compatible, pins, pads


def _pin_pad_mismatch_class(pins: list[str], pads: list[str]) -> str:
    missing_pins = set(pins) - set(pads)
    if not missing_pins:
        return "compatible"
    if all(pin.upper().startswith("NC") for pin in missing_pins):
        return "non_electrical_nc_difference"
    return "electrical_difference"


def _invalid_footprint_id(footprint_id: str) -> bool:
    if not footprint_id:
        return True
    if ":" not in footprint_id:
        return False
    return not footprint_id.split(":", 1)[1]


def _normalized_physical_reference_map(
    paired_refs: Iterable[str],
    generated: GeneratedDesign,
) -> dict[str, str]:
    """Return deterministic, case-insensitively unique KiCad references."""
    used = {
        reference.casefold()
        for reference in (
            set(generated.schematic_locations) | set(generated.board_locations)
        )
    }
    result: dict[str, str] = {}
    for reference in sorted(paired_refs, key=natural_key):
        if NUMERIC_REFERENCE_SUFFIX_PATTERN.search(reference):
            result[reference] = reference
            continue

        suffix = 1
        candidate = f"{reference}{suffix}"
        while candidate.casefold() in used:
            suffix += 1
            candidate = f"{reference}{suffix}"
        used.add(candidate.casefold())
        result[reference] = candidate
    return result


def _library_catalog(footprint_dir: Path) -> dict[str, Any]:
    by_stem: dict[str, Path] = {}
    by_stem_casefold: dict[str, list[str]] = defaultdict(list)
    by_internal: dict[str, list[str]] = defaultdict(list)
    by_internal_casefold: dict[str, list[str]] = defaultdict(list)
    entries: list[dict[str, str]] = []
    for path in sorted(footprint_dir.glob("*.kicad_mod")):
        text = path.read_text(encoding="utf-8")
        match = LIBRARY_FOOTPRINT_PATTERN.search(text)
        internal = match.group(1) if match else path.stem
        by_stem[path.stem] = path
        by_stem_casefold[path.stem.casefold()].append(path.stem)
        by_internal[internal].append(path.stem)
        by_internal_casefold[internal.casefold()].append(path.stem)
        entries.append({"file": path.name, "stem": path.stem, "internal_name": internal})
    return {
        "by_stem": by_stem,
        "by_stem_casefold": dict(by_stem_casefold),
        "by_internal": dict(by_internal),
        "by_internal_casefold": dict(by_internal_casefold),
        "entries": entries,
    }


def _normalize_project_footprint_id(
    footprint_id: str,
    catalog: dict[str, Any],
) -> tuple[str, str]:
    if not footprint_id or ":" not in footprint_id:
        return footprint_id, "not_project_library"
    library, name = footprint_id.split(":", 1)
    canonical_library = "project-easyedapro"
    is_import_alias = (
        library != canonical_library
        and library.casefold().endswith("-easyedapro")
    )
    if library != canonical_library and not is_import_alias:
        return footprint_id, "not_project_library"
    if name in catalog["by_stem"]:
        normalized = f"{canonical_library}:{name}"
        return normalized, "library_alias" if is_import_alias else "exact"
    casefold_stems = catalog["by_stem_casefold"].get(name.casefold(), [])
    if len(casefold_stems) == 1:
        return (
            f"{canonical_library}:{casefold_stems[0]}",
            "case_insensitive_filename",
        )
    if len(casefold_stems) > 1:
        return footprint_id, "ambiguous_case_insensitive_filename"
    matches = catalog["by_internal"].get(name, [])
    if len(matches) == 1:
        return f"{canonical_library}:{matches[0]}", "internal_name"
    if len(matches) > 1:
        return footprint_id, "ambiguous_internal_name"
    casefold_internal = catalog["by_internal_casefold"].get(name.casefold(), [])
    if len(casefold_internal) == 1:
        return (
            f"{canonical_library}:{casefold_internal[0]}",
            "case_insensitive_internal_name",
        )
    if len(casefold_internal) > 1:
        return footprint_id, "ambiguous_case_insensitive_internal_name"
    return f"{canonical_library}:{name}", "missing"


def _normalize_node_footprint(
    node: str,
    *,
    board: bool,
    reference: str,
    catalog: dict[str, Any],
    journal: ReconcileJournal,
) -> tuple[str, str, str]:
    old = _footprint_id(node, board=board)
    normalized, method = _normalize_project_footprint_id(old, catalog)
    replace = _replace_board_footprint_id if board else _replace_footprint_property
    node, _ = replace(node, normalized)
    if normalized != old:
        journal.normalized_footprint_ids.append(
            {
                "reference": reference,
                "old": old,
                "new": normalized,
                "method": method,
            }
        )
    if ":" in normalized:
        library, name = normalized.split(":", 1)
        if library == "project-easyedapro" and name:
            journal.used_footprints.add(name)
    return node, old, normalized


def _source_seed(item: dict[str, Any] | None, fallback: str) -> str:
    if not item:
        return fallback
    return (
        str(item.get("unique_id") or "")
        or str(item.get("object_id") or "")
        or str(item.get("designator") or "")
        or fallback
    )


def _index_unique(
    items: list[dict[str, Any]],
    key: str,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in items:
        value = str(item.get(key) or "")
        if value:
            grouped[value].append(item)
    return (
        {value: values[0] for value, values in grouped.items() if len(values) == 1},
        sorted(value for value, values in grouped.items() if len(values) > 1),
    )


def _group_records(
    items: list[dict[str, Any]],
    key: str,
) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in items:
        value = str(item.get(key) or "")
        if value:
            grouped[value].append(item)
    return dict(grouped)


def _unit_number(node: str) -> int:
    match = UNIT_PATTERN.search(node)
    return int(match.group(1)) if match else 0


def _channel_source_component(
    pcb_item: dict[str, Any],
    schematic_items: list[dict[str, Any]],
) -> dict[str, Any] | None:
    channel = str(pcb_item.get("channel_id") or "").removeprefix("$")
    if not channel:
        return None
    for item in schematic_items:
        sheet = Path(str(item.get("source_file") or "")).stem
        if f"{sheet}{item.get('object_id', '')}" == channel:
            return item
    return None


def _legitimate_multi_unit_refs(
    schematic_groups: dict[str, list[dict[str, Any]]],
) -> set[str]:
    result: set[str] = set()
    for ref, items in schematic_groups.items():
        unique_ids = {str(item.get("unique_id") or "") for item in items}
        unique_ids.discard("")
        device_ids = {str(item.get("device_id") or "") for item in items}
        device_ids.discard("")
        component_names = {
            str(item.get("component_name") or "") for item in items
        }
        component_names.discard("")
        if len(items) > 1 and (
            len(unique_ids) == 1
            or (len(device_ids) == 1 and len(component_names) > 1)
        ):
            result.add(ref)
    return result


# 在源端关联清单中识别可唯一确认的物理元件，并保留重复位号和多单元证据。
def _physical_pair_index(
    manifest: dict[str, Any],
) -> tuple[dict[str, dict[str, Any]], list[str], set[str]]:
    existing, duplicate_existing = _index_unique(manifest["pairs"], "designator")
    schematic_groups = _group_records(manifest["schematic_components"], "designator")
    pcb_groups = _group_records(manifest["pcb_components"], "designator")
    multi_unit_refs = _legitimate_multi_unit_refs(schematic_groups)
    ambiguous = set(duplicate_existing)
    already_paired_pcb = {
        str((item.get("pcb") or {}).get("object_id") or "")
        for item in manifest["pairs"]
    }

    for ref in sorted(multi_unit_refs & set(pcb_groups)):
        schematic_items = schematic_groups[ref]
        pcb_items = [
            item
            for item in pcb_groups[ref]
            if str(item.get("object_id") or "") not in already_paired_pcb
        ]
        if not pcb_items:
            continue
        if len(pcb_items) != 1:
            ambiguous.add(ref)
            continue
        pcb_item = pcb_items[0]
        unique_id = str(pcb_item.get("unique_id") or "")
        schematic_unique_ids = {
            str(item.get("unique_id") or "") for item in schematic_items
        }
        schematic_unique_ids.discard("")
        schematic_devices = {
            str(item.get("device_id") or "") for item in schematic_items
        }
        schematic_devices.discard("")
        pcb_device = str(pcb_item.get("device_id") or "")
        if (
            unique_id
            and unique_id not in schematic_unique_ids
            and not (len(schematic_devices) == 1 and pcb_device in schematic_devices)
        ):
            ambiguous.add(ref)
            continue
        primary = (
            _channel_source_component(pcb_item, schematic_items)
            or next(
                (
                    item
                    for item in schematic_items
                    if str(item.get("unique_id") or "") == unique_id
                ),
                None,
            )
            or schematic_items[0]
        )
        existing[ref] = {
            "match_method": "multi_unit_unique_id" if unique_id else "multi_unit_reference",
            "match_key": unique_id or ref,
            "designator": ref,
            "schematic": primary,
            "schematic_units": schematic_items,
            "pcb": pcb_item,
        }
    return existing, sorted(ambiguous), multi_unit_refs


def _primary_schematic_location(
    locations: list[tuple[Path, NodeRange, str]],
    pair: dict[str, Any],
    hierarchy_file_order: dict[Path, int],
) -> tuple[Path, NodeRange, str]:
    ordered_locations = [
        location
        for location in locations
        if location[0].resolve() in hierarchy_file_order
    ]
    if ordered_locations:
        return min(
            ordered_locations,
            key=lambda location: (
                hierarchy_file_order[location[0].resolve()],
                location[1].start,
            ),
        )

    source_item = pair.get("schematic") or {}
    sheet = Path(str(source_item.get("source_file") or "")).stem
    component_name = str(source_item.get("component_name") or "")
    part_match = re.search(r"\.([A-Z])$", component_name, re.IGNORECASE)
    wanted_unit = (
        ord(part_match.group(1).upper()) - ord("A") + 1 if part_match else 1
    )
    same_sheet = [
        location
        for location in locations
        if sheet and location[0].name.startswith(f"{sheet}_")
    ]
    candidates = same_sheet or locations
    return min(
        candidates,
        key=lambda location: (
            _unit_number(location[2]) != wanted_unit,
            _unit_number(location[2]) != 1,
            _unit_number(location[2]),
            location[0].name,
            location[1].start,
        ),
    )


# 按原理图页引用关系确定扫描次序。
def _schematic_hierarchy_file_order(output_dir: Path) -> dict[Path, int]:
    root = (output_dir / "project.kicad_sch").resolve()
    if not root.is_file():
        return {}

    result: dict[Path, int] = {}
    active: set[Path] = set()

    def visit(path: Path) -> None:
        resolved = path.resolve()
        if resolved in result or resolved in active or not resolved.is_file():
            return
        active.add(resolved)
        result[resolved] = len(result)
        lines = resolved.read_text(encoding="utf-8").splitlines(keepends=True)
        children: list[tuple[tuple[Any, ...], Path]] = []
        for sheet in _top_level_nodes(lines, "sheet"):
            match = SHEETFILE_PROPERTY_PATTERN.search(sheet.text)
            if not match:
                continue
            page_match = SHEET_PAGE_PATTERN.search(sheet.text)
            order_value = page_match.group(1) if page_match else match.group(1)
            children.append(
                (natural_key(order_value), resolved.parent / match.group(1))
            )
        for _, child in sorted(children, key=lambda item: item[0]):
            visit(child)
        active.remove(resolved)

    visit(root)
    return result


def _remaining_duplicate_uuids(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    values = [match.group(2).lower() for match in UUID_PATTERN.finditer(text)]
    counts = Counter(values)
    duplicates = {key: value for key, value in counts.items() if value > 1}
    return {
        "uuid_count": len(values),
        "unique_uuid_count": len(counts),
        "duplicate_uuid_groups": len(duplicates),
        "duplicate_uuid_instances": sum(value - 1 for value in duplicates.values()),
        "examples": dict(sorted(duplicates.items())[:20]),
    }


def _board_schematic_link_report(
    path: Path,
    expected_paths: Iterable[str],
) -> dict[str, Any]:
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    records: list[dict[str, str]] = []
    board_only_references: list[str] = []
    for node in _top_level_nodes(lines, "footprint"):
        reference = _reference(node.text)
        path_match = BOARD_PATH_PATTERN.search(node.text)
        attr_match = BOARD_ATTR_PATTERN.search(node.text)
        if path_match:
            records.append(
                {
                    "reference": reference,
                    "path": path_match.group(2),
                }
            )
        if attr_match and "board_only" in attr_match.group(2).split():
            board_only_references.append(reference)

    path_counts = Counter(item["path"] for item in records)
    duplicate_paths = sorted(
        value for value, count in path_counts.items() if count > 1
    )
    expected = set(expected_paths)
    actual = set(path_counts)
    return {
        "linked_footprints": len(records),
        "unique_link_paths": len(actual),
        "duplicate_link_paths": duplicate_paths,
        "missing_expected_paths": sorted(expected - actual),
        "unexpected_paths": sorted(actual - expected),
        "board_only_footprints": len(board_only_references),
        "board_only_references": sorted(board_only_references),
    }


# 索引生成的原理图符号、PCB 封装及 UUID，供后续按对象定位。
def _index_generated_design(output_dir: Path) -> GeneratedDesign:
    schematic_files = sorted(
        path
        for path in output_dir.rglob("*.kicad_sch")
        if "_import_source" not in path.relative_to(output_dir).parts
        and not any(
            part.startswith(".") for part in path.relative_to(output_dir).parts
        )
    )
    schematic_file_lines: dict[Path, list[str]] = {}
    schematic_locations: dict[str, list[SchematicLocation]] = defaultdict(list)
    non_physical_locations: list[SchematicLocation] = []
    power_symbol_locations: list[SchematicLocation] = []
    used_power_references: set[str] = set()
    for path in schematic_files:
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        schematic_file_lines[path] = lines
        for node in _top_level_nodes(lines, "symbol"):
            match = REFERENCE_PATTERN.search(node.text)
            raw_reference = match.group(1) if match else ""
            if raw_reference.startswith("#PWR"):
                power_symbol_locations.append((path, node, node.text))
                if not raw_reference.endswith("?"):
                    used_power_references.add(raw_reference)
            lib_id_match = LIB_ID_PATTERN.search(node.text)
            lib_id = lib_id_match.group(1) if lib_id_match else ""
            if (
                NON_PHYSICAL_VALUE_PATTERN.fullmatch(_value(node.text))
                or NON_PHYSICAL_LIB_ID_PATTERN.search(lib_id)
            ):
                non_physical_locations.append((path, node, node.text))
                continue
            reference = _reference(node.text)
            if reference:
                schematic_locations[reference].append((path, node, node.text))

    board_path = output_dir / "project.kicad_pcb"
    board_lines = board_path.read_text(encoding="utf-8").splitlines(keepends=True)
    board_nodes = _top_level_nodes(board_lines, "footprint")
    board_locations: dict[str, list[NodeRange]] = defaultdict(list)
    for node in board_nodes:
        reference = _reference(node.text)
        if reference:
            board_locations[reference].append(node)

    return GeneratedDesign(
        schematic_files=schematic_files,
        schematic_file_lines=schematic_file_lines,
        schematic_locations=schematic_locations,
        non_physical_locations=non_physical_locations,
        power_symbol_locations=power_symbol_locations,
        used_power_references=used_power_references,
        root_schematic_uuid=_root_schematic_uuid(
            output_dir / "project.kicad_sch"
        ),
        hierarchy_file_order=_schematic_hierarchy_file_order(output_dir),
        board_path=board_path,
        board_lines=board_lines,
        board_nodes=board_nodes,
        board_locations=board_locations,
    )


def _next_available_reference(base: str, used: set[str]) -> str:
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


def _normalization_targets(
    *,
    domain: str,
    source_items: list[dict[str, Any]],
    pair_by_object: dict[str, dict[str, Any]],
    base_reference: str,
    used: set[str],
) -> list[tuple[str, dict[str, Any], bool]]:
    targets: list[tuple[str, dict[str, Any], bool]] = []
    for item in source_items:
        object_id = str(item.get("object_id") or "")
        pair = pair_by_object.get(object_id)
        if pair is not None:
            target = str(pair.get("designator") or base_reference)
            targets.append((target, item, True))
            used.add(target.casefold())
            continue
        target = base_reference
        if target.casefold() in used:
            target = _next_available_reference(base_reference, used)
        used.add(target.casefold())
        targets.append((target, item, False))
    return targets


# 根据源关联处理重复位号，并记录无法唯一解析的对象。
def _normalize_generated_references_from_manifest(
    manifest: dict[str, Any],
    output_dir: Path,
) -> dict[str, Any]:
    generated = _index_generated_design(output_dir)
    schematic_groups = _group_records(
        manifest["schematic_components"], "designator"
    )
    pcb_groups = _group_records(manifest["pcb_components"], "designator")
    multi_unit_refs = _legitimate_multi_unit_refs(schematic_groups)
    pair_by_schematic_object = {
        str((pair.get("schematic") or {}).get("object_id") or ""): pair
        for pair in manifest["pairs"]
    }
    pair_by_pcb_object = {
        str((pair.get("pcb") or {}).get("object_id") or ""): pair
        for pair in manifest["pairs"]
    }
    pair_references = {
        str(pair.get("designator") or "").casefold()
        for pair in manifest["pairs"]
        if pair.get("designator")
    }
    used_schematic = {
        ref.casefold()
        for ref, locations in generated.schematic_locations.items()
        if len(locations) == 1
    } | set(pair_references)
    used_board = {
        ref.casefold()
        for ref, locations in generated.board_locations.items()
        if len(locations) == 1
    } | set(pair_references)
    errors: list[dict[str, Any]] = []
    actions: list[dict[str, Any]] = []
    schematic_replacements: dict[Path, list[tuple[NodeRange, str]]] = defaultdict(list)
    board_replacements: list[tuple[NodeRange, str]] = []

    for reference, locations in sorted(generated.schematic_locations.items()):
        if len(locations) < 2 or reference in multi_unit_refs:
            continue
        source_items = schematic_groups.get(reference, [])
        if len(source_items) != len(locations):
            errors.append(
                {
                    "kind": "schematic_occurrence_count_mismatch",
                    "reference": reference,
                    "source_count": len(source_items),
                    "generated_count": len(locations),
                }
            )
            continue
        targets = _normalization_targets(
            domain="schematic",
            source_items=source_items,
            pair_by_object=pair_by_schematic_object,
            base_reference=reference,
            used=used_schematic,
        )
        if len({item[0].casefold() for item in targets}) != len(targets):
            errors.append(
                {"kind": "duplicate_schematic_targets", "reference": reference}
            )
            continue
        for (path, node, original), (target, source_item, paired) in zip(
            locations, targets, strict=True
        ):
            updated, _ = _replace_symbol_reference(original, target)
            schematic_replacements[path].append((node, updated))
            actions.append(
                {
                    "domain": "schematic",
                    "old_reference": reference,
                    "new_reference": target,
                    "source_object_id": source_item.get("object_id"),
                    "paired": paired,
                    "file": str(path.relative_to(output_dir)),
                }
            )

    for reference, locations in sorted(generated.board_locations.items()):
        if len(locations) < 2:
            continue
        source_items = pcb_groups.get(reference, [])
        if len(source_items) != len(locations):
            errors.append(
                {
                    "kind": "pcb_occurrence_count_mismatch",
                    "reference": reference,
                    "source_count": len(source_items),
                    "generated_count": len(locations),
                }
            )
            continue
        targets = _normalization_targets(
            domain="pcb",
            source_items=source_items,
            pair_by_object=pair_by_pcb_object,
            base_reference=reference,
            used=used_board,
        )
        if len({item[0].casefold() for item in targets}) != len(targets):
            errors.append({"kind": "duplicate_pcb_targets", "reference": reference})
            continue
        for node, (target, source_item, paired) in zip(
            locations, targets, strict=True
        ):
            updated, _ = _replace_symbol_reference(node.text, target)
            board_replacements.append((node, updated))
            actions.append(
                {
                    "domain": "pcb",
                    "old_reference": reference,
                    "new_reference": target,
                    "source_object_id": source_item.get("object_id"),
                    "paired": paired,
                    "file": generated.board_path.name,
                }
            )

    if not errors:
        for path, replacements in schematic_replacements.items():
            lines = generated.schematic_file_lines[path]
            path.write_text(
                "".join(_replace_nodes(lines, replacements)), encoding="utf-8"
            )
        if board_replacements:
            generated.board_path.write_text(
                "".join(
                    _replace_nodes(generated.board_lines, board_replacements)
                ),
                encoding="utf-8",
            )

        final = _index_generated_design(output_dir)
        remaining_schematic = sorted(
            ref
            for ref, locations in final.schematic_locations.items()
            if len(locations) > 1 and ref not in multi_unit_refs
        )
        remaining_board = sorted(
            ref
            for ref, locations in final.board_locations.items()
            if len(locations) > 1
        )
        if remaining_schematic or remaining_board:
            errors.append(
                {
                    "kind": "remaining_duplicate_references",
                    "schematic": remaining_schematic,
                    "pcb": remaining_board,
                }
            )

    return {
        "schema": "jlc2kicad-reference-normalization/v1",
        "status": "error" if errors else "success",
        "counts": {
            "rewritten_schematic_instances": sum(
                item["domain"] == "schematic" for item in actions
            ),
            "rewritten_pcb_footprints": sum(
                item["domain"] == "pcb" for item in actions
            ),
            "paired_rewrites": sum(item["paired"] for item in actions),
            "board_only_rewrites": sum(
                item["domain"] == "pcb" and not item["paired"]
                for item in actions
            ),
        },
        "actions": actions,
        "multi_unit_references": sorted(multi_unit_refs),
        "source_reference_rewrites": manifest.get("reference_rewrites", []),
        "errors": errors,
    }


def normalize_generated_references(
    source: Path,
    design: dict[str, Any],
    output_dir: Path,
) -> dict[str, Any]:
    manifest = build_design_link_manifest(
        source,
        str(design["schematic_id"]),
        str(design["pcb_id"]),
    )
    return _normalize_generated_references_from_manifest(manifest, output_dir)


def _validate_reference_uniqueness(
    generated: GeneratedDesign,
    duplicate_pair_refs: Iterable[str],
    multi_unit_source_refs: set[str],
) -> None:
    duplicate_schematic = {
        reference
        for reference, values in generated.schematic_locations.items()
        if len(values) > 1 and reference not in multi_unit_source_refs
    }
    duplicate_board = {
        reference
        for reference, values in generated.board_locations.items()
        if len(values) > 1
    }
    fatal = sorted(set(duplicate_pair_refs) | duplicate_schematic | duplicate_board)
    if fatal:
        raise ValueError(
            "无法安全修复原理图/PCB关联，存在重复位号: "
            + ", ".join(fatal[:30])
        )


# 按已有适用条件修复特殊符号的位号和实例身份。
def _repair_special_symbols(
    output_dir: Path,
    generated: GeneratedDesign,
    journal: ReconcileJournal,
) -> None:
    for index, (path, node, original) in enumerate(
        generated.non_physical_locations,
        start=1,
    ):
        final_reference = f"#SHORT{index:04d}"
        text, old_reference = _replace_symbol_reference(
            original,
            final_reference,
        )
        old_footprint = _footprint_id(text, board=False)
        text, footprint_cleared = _replace_footprint_property(text, "")
        text, changed_flags, missing_flags = _exclude_schematic_symbol_from_board(
            text,
            remove_from_bom=True,
            mark_dnp=True,
        )
        item = {
            "reference": old_reference,
            "final_reference": final_reference,
            "schematic_file": str(path.relative_to(output_dir)),
            "unit": _unit_number(original),
            "value": _value(original),
            "old_footprint": old_footprint,
            "footprint_cleared": footprint_cleared,
            "reason": "easyedapro_short_sort_symbol",
            "changed_flags": changed_flags,
            "missing_flags": missing_flags,
        }
        journal.non_physical_exclusions.append(item)
        if missing_flags:
            journal.schematic_only_exclusion_errors.append(item)
        journal.schematic_replacements[path].append((node, text))

    next_power_index = 1
    for path, node, original in generated.power_symbol_locations:
        match = REFERENCE_PATTERN.search(original)
        old_reference = match.group(1) if match else ""
        final_reference = old_reference
        if old_reference.endswith("?"):
            while (
                f"#PWR{next_power_index:04d}"
                in generated.used_power_references
            ):
                next_power_index += 1
            final_reference = f"#PWR{next_power_index:04d}"
            next_power_index += 1
            generated.used_power_references.add(final_reference)

        text, old_reference = _replace_symbol_reference(
            original,
            final_reference,
        )
        old_footprint = _footprint_id(text, board=False)
        text, footprint_cleared = _replace_footprint_property(text, "")
        text, changed_flags, missing_flags = _exclude_schematic_symbol_from_board(
            text,
            remove_from_bom=True,
            mark_dnp=False,
        )
        item = {
            "old_reference": old_reference,
            "final_reference": final_reference,
            "schematic_file": str(path.relative_to(output_dir)),
            "value": _value(original),
            "old_footprint": old_footprint,
            "footprint_cleared": footprint_cleared,
            "changed_flags": changed_flags,
            "missing_flags": missing_flags,
        }
        journal.normalized_power_symbols.append(item)
        if old_reference != final_reference:
            journal.annotated_power_symbols.append(item)
        if missing_flags:
            journal.schematic_only_exclusion_errors.append(
                {
                    "reference": final_reference,
                    "schematic_file": str(path.relative_to(output_dir)),
                    "value": _value(original),
                    "reason": "power_symbol_normalization",
                    "missing_flags": missing_flags,
                }
            )
        journal.schematic_replacements[path].append((node, text))


# 对已确认的符号和封装配对，协调位号、实例路径及库标识。
def _repair_physical_pair(
    *,
    reference: str,
    final_reference: str,
    symbol_locations: list[SchematicLocation],
    footprint_range: NodeRange,
    pair: dict[str, Any],
    output_dir: Path,
    project_namespace: UUID,
    catalog: dict[str, Any],
    generated: GeneratedDesign,
    journal: ReconcileJournal,
) -> None:
    seed = _source_seed(pair.get("pcb"), reference)
    link_uuid = uuid5(project_namespace, f"component:{seed}")
    footprint_text, old_board_fpid, normalized_board_fpid = (
        _normalize_node_footprint(
            footprint_range.text,
            board=True,
            reference=reference,
            catalog=catalog,
            journal=journal,
        )
    )
    footprint_text, _ = _replace_symbol_reference(
        footprint_text,
        final_reference,
    )
    if final_reference != reference:
        journal.normalized_physical_references.append(
            {
                "source_reference": reference,
                "final_reference": final_reference,
            }
        )
    primary_location = _primary_schematic_location(
        symbol_locations,
        pair,
        generated.hierarchy_file_order,
    )
    compatibility_rows = []
    for _, _, symbol_text in symbol_locations:
        compatible, pins, pads = _pins_and_pads_compatible(
            symbol_text,
            footprint_text,
        )
        compatibility_rows.append(
            (
                compatible,
                pins,
                pads,
                _pin_pad_mismatch_class(pins, pads),
            )
        )
    quarantine = any(
        mismatch_class != "compatible"
        for _, _, _, mismatch_class in compatibility_rows
    )

    unit_results: list[dict[str, Any]] = []
    backannotated_count = 0
    schematic_uuid_count = 0
    old_schematic_fpid = _footprint_id(primary_location[2], board=False)
    for unit_index, (
        (path, symbol_range, original_symbol_text),
        (compatible, pins, pads, mismatch_class),
    ) in enumerate(zip(symbol_locations, compatibility_rows)):
        symbol_text, _ = _replace_symbol_reference(
            original_symbol_text,
            final_reference,
        )
        unit_old_fpid = _footprint_id(symbol_text, board=False)
        footprint_backannotated = False
        if not _invalid_footprint_id(normalized_board_fpid):
            symbol_text, footprint_backannotated = _replace_footprint_property(
                symbol_text,
                normalized_board_fpid,
            )
            backannotated_count += bool(footprint_backannotated)
        if not compatible:
            journal.incompatible.append(
                {
                    "reference": final_reference,
                    "source_reference": reference,
                    "schematic_file": str(path.relative_to(output_dir)),
                    "unit": _unit_number(symbol_text),
                    "schematic_pins": pins,
                    "pcb_pads": pads,
                    "schematic_footprint": unit_old_fpid,
                    "pcb_footprint": normalized_board_fpid,
                    "mismatch_class": mismatch_class,
                    "safety_action": "exclude_symbol_and_mark_board_only",
                }
            )

        exclusion_flags: list[str] = []
        exclusion_missing_flags: list[str] = []
        if quarantine:
            (
                symbol_text,
                exclusion_flags,
                exclusion_missing_flags,
            ) = _exclude_schematic_symbol_from_board(
                symbol_text,
                remove_from_bom=False,
                mark_dnp=False,
            )
            if exclusion_missing_flags:
                journal.schematic_only_exclusion_errors.append(
                    {
                        "reference": final_reference,
                        "source_reference": reference,
                        "schematic_file": str(path.relative_to(output_dir)),
                        "unit": _unit_number(symbol_text),
                        "value": _value(symbol_text),
                        "footprint": normalized_board_fpid,
                        "reason": "pin_pad_difference",
                        "changed_flags": exclusion_flags,
                        "missing_flags": exclusion_missing_flags,
                    }
                )

        is_linked_unit = (
            path,
            symbol_range,
            original_symbol_text,
        ) == primary_location
        symbol_uuid = (
            link_uuid
            if is_linked_unit
            else uuid5(
                project_namespace,
                "component-unit:"
                f"{seed}:{path.relative_to(output_dir)}:"
                f"{_unit_number(symbol_text)}:{unit_index}",
            )
        )
        symbol_text, unit_uuid_count = _replace_node_uuids(
            symbol_text,
            symbol_uuid,
            project_namespace,
            "schematic:"
            f"{seed}:{path.relative_to(output_dir)}:"
            f"{_unit_number(symbol_text)}:{unit_index}",
        )
        schematic_uuid_count += unit_uuid_count
        journal.schematic_replacements[path].append((symbol_range, symbol_text))
        unit_results.append(
            {
                "schematic_file": str(path.relative_to(output_dir)),
                "unit": _unit_number(original_symbol_text),
                "old_schematic_uuid": _first_uuid(original_symbol_text),
                "final_schematic_uuid": str(symbol_uuid),
                "linked_to_pcb": is_linked_unit,
                "old_schematic_footprint": unit_old_fpid,
                "footprint_backannotated": footprint_backannotated,
                "pin_pad_compatible": compatible,
                "pin_pad_mismatch_class": mismatch_class,
                "board_update_excluded": quarantine,
                "exclusion_changed_flags": exclusion_flags,
            }
        )

    board_object_uuid = uuid5(project_namespace, f"pcb-object:{seed}")
    footprint_text, pcb_uuid_count = _replace_node_uuids(
        footprint_text,
        board_object_uuid,
        project_namespace,
        f"pcb:{seed}",
    )
    board_link_path = ""
    if quarantine:
        footprint_text, _ = _remove_board_path(footprint_text)
        footprint_text, board_only_changed = _mark_board_only(footprint_text)
        journal.quarantined_physical.append(
            {
                "reference": final_reference,
                "source_reference": reference,
                "schematic_file": str(
                    primary_location[0].relative_to(output_dir)
                ),
                "footprint": normalized_board_fpid,
                "reason": "pin_pad_difference",
                "board_only_changed": board_only_changed,
            }
        )
    else:
        board_link_path = _symbol_instance_path(
            primary_location[2],
            reference,
            link_uuid,
            generated.root_schematic_uuid,
        )
        footprint_text, _ = _set_board_path(
            footprint_text,
            board_link_path,
        )
    journal.board_replacements.append((footprint_range, footprint_text))
    journal.pairs.append(
        {
            "reference": final_reference,
            "source_reference": reference,
            "match_method": pair["match_method"],
            "source_unique_id": pair["pcb"].get("unique_id")
            or pair["schematic"].get("unique_id"),
            "schematic_file": next(
                item["schematic_file"]
                for item in unit_results
                if item["linked_to_pcb"]
            ),
            "schematic_unit_count": len(unit_results),
            "schematic_units": unit_results,
            "old_schematic_uuid": next(
                item["old_schematic_uuid"]
                for item in unit_results
                if item["linked_to_pcb"]
            ),
            "old_pcb_uuid": _first_uuid(footprint_range.text),
            "linked_uuid": str(link_uuid),
            "board_object_uuid": str(board_object_uuid),
            "board_link_path": board_link_path,
            "association_status": (
                "board_only_pin_pad_mismatch" if quarantine else "linked"
            ),
            "old_schematic_footprint": old_schematic_fpid,
            "old_pcb_footprint": old_board_fpid,
            "final_footprint": normalized_board_fpid,
            "footprints_backannotated": backannotated_count,
            "footprint_backannotated": bool(backannotated_count),
            "pin_pad_compatible": all(
                item["pin_pad_compatible"] for item in unit_results
            ),
            "schematic_uuid_items": schematic_uuid_count,
            "pcb_uuid_items": pcb_uuid_count,
        }
    )


def _repair_unpaired_board_footprints(
    *,
    paired_refs: set[str],
    source_pcb_by_ref: dict[str, dict[str, Any]],
    project_namespace: UUID,
    catalog: dict[str, Any],
    generated: GeneratedDesign,
    journal: ReconcileJournal,
) -> None:
    for reference, nodes in generated.board_locations.items():
        if reference in paired_refs:
            continue
        node = nodes[0]
        # Native PCB identities are normalized before reconciliation. File line
        # positions vary with native serialization order and cannot be seeds.
        # Preserve the verified geometry-derived native identity as the fallback.
        native_identity = _first_uuid(node.text)
        seed = _source_seed(
            source_pcb_by_ref.get(reference),
            f"{reference}:{native_identity}" if native_identity else "",
        )
        if not seed:
            raise ValueError('Unpaired PCB footprint has no source/native identity')
        text, _, _ = _normalize_node_footprint(
            node.text,
            board=True,
            reference=reference,
            catalog=catalog,
            journal=journal,
        )
        text, _ = _replace_node_uuids(
            text,
            uuid5(project_namespace, f"pcb-only:{seed}"),
            project_namespace,
            f"pcb-only:{seed}",
        )
        text, _ = _remove_board_path(text)
        text, _ = _mark_board_only(text)
        journal.board_replacements.append((node, text))


def _repair_unpaired_schematic_symbols(
    *,
    paired_refs: set[str],
    source_sch_by_ref: dict[str, dict[str, Any]],
    source_sch_groups: dict[str, list[dict[str, Any]]],
    source_pcb_references: set[str],
    output_dir: Path,
    project_namespace: UUID,
    catalog: dict[str, Any],
    generated: GeneratedDesign,
    journal: ReconcileJournal,
) -> None:
    for reference, locations in generated.schematic_locations.items():
        if reference in paired_refs:
            continue
        source_items = source_sch_groups.get(reference, [])
        source_item = source_sch_by_ref.get(reference) or (
            source_items[0] if source_items else None
        )
        if source_item is None:
            continue
        for unit_index, (path, node, original) in enumerate(locations):
            seed = _source_seed(
                source_item,
                f"{reference}:{path.relative_to(output_dir)}:"
                f"{node.start}:{unit_index}",
            )
            uuid_seed = (
                f"{seed}:{path.relative_to(output_dir)}:"
                f"{_unit_number(original)}:{unit_index}"
            )
            text, _ = _replace_node_uuids(
                original,
                uuid5(project_namespace, f"schematic-only:{uuid_seed}"),
                project_namespace,
                f"schematic-only:{uuid_seed}",
            )
            text, _, normalized_fpid = _normalize_node_footprint(
                text,
                board=False,
                reference=reference,
                catalog=catalog,
                journal=journal,
            )
            value = _value(text)
            should_exclude = (
                reference not in generated.board_locations
                and reference not in source_pcb_references
                and bool(normalized_fpid)
                and bool(NOT_INSTALLED_VALUE_PATTERN.search(value))
            )
            if should_exclude:
                text, changed_flags, missing_flags = (
                    _exclude_schematic_symbol_from_board(text)
                )
                item = {
                    "reference": reference,
                    "schematic_file": str(path.relative_to(output_dir)),
                    "unit": _unit_number(text),
                    "value": value,
                    "footprint": normalized_fpid,
                    "reason": "value_contains_/NI_and_absent_from_source_pcb",
                    "changed_flags": changed_flags,
                }
                journal.schematic_only_exclusions.append(item)
                if missing_flags:
                    journal.schematic_only_exclusion_errors.append(
                        {**item, "missing_flags": missing_flags}
                    )
            journal.schematic_replacements[path].append((node, text))


# 提交已记录的节点替换，并汇总提交后的关联校验结果。
def _commit_reconciliation(
    generated: GeneratedDesign,
    journal: ReconcileJournal,
) -> dict[str, Any]:
    expected_paths = [
        str(item["board_link_path"])
        for item in journal.pairs
        if item["board_link_path"]
    ]
    duplicates = sorted(
        path for path, count in Counter(expected_paths).items() if count > 1
    )
    if duplicates:
        raise ValueError(
            "无法安全修复原理图/PCB关联，生成了重复层级路径: "
            + ", ".join(duplicates[:30])
        )

    for path, replacements in journal.schematic_replacements.items():
        updated = _replace_nodes(
            generated.schematic_file_lines[path],
            replacements,
        )
        path.write_text("".join(updated), encoding="utf-8")
    generated.board_path.write_text(
        "".join(
            _replace_nodes(
                generated.board_lines,
                journal.board_replacements,
            )
        ),
        encoding="utf-8",
    )
    validation = _board_schematic_link_report(
        generated.board_path,
        expected_paths,
    )
    if (
        validation["duplicate_link_paths"]
        or validation["missing_expected_paths"]
    ):
        raise ValueError(
            "原理图/PCB层级关联验证失败: "
            f"duplicate={validation['duplicate_link_paths'][:10]}, "
            f"missing={validation['missing_expected_paths'][:10]}"
        )
    return validation


def _build_reconcile_report(
    *,
    manifest: dict[str, Any],
    duplicate_source_sch_refs: list[str],
    duplicate_source_pcb_refs: list[str],
    output_dir: Path,
    generated: GeneratedDesign,
    journal: ReconcileJournal,
    board_link_validation: dict[str, Any],
) -> dict[str, Any]:
    schematic_refs = set(generated.schematic_locations)
    board_refs = set(generated.board_locations)
    return {
        "schema": "jlc2kicad-link-repair/v2",
        "status": (
            "error"
            if journal.schematic_only_exclusion_errors
            else ("success" if not journal.incompatible else "warning")
        ),
        "policy": "preserve_pcb_footprints",
        "schematic_only_policy": (
            "exclude_nonphysical_and_/NI_symbols; "
            "quarantine_all_pin_pad_mismatches"
        ),
        "source_manifest": manifest,
        "counts": {
            "source_pairs": len(manifest["pairs"]),
            "generated_schematic_symbols": sum(
                len(items)
                for items in generated.schematic_locations.values()
            ),
            "generated_pcb_footprints": len(generated.board_nodes),
            "repaired_pairs": len(journal.pairs),
            "repaired_schematic_units": sum(
                item["schematic_unit_count"] for item in journal.pairs
            ),
            "footprints_backannotated": sum(
                item["footprints_backannotated"] for item in journal.pairs
            ),
            "normalized_footprint_ids": len(
                journal.normalized_footprint_ids
            ),
            "pin_pad_incompatible": len(journal.incompatible),
            "linked_board_footprints": board_link_validation[
                "linked_footprints"
            ],
            "quarantined_physical_pairs": len(
                journal.quarantined_physical
            ),
            "non_physical_exclusion_instances": len(
                journal.non_physical_exclusions
            ),
            "power_symbols_annotated": len(
                journal.annotated_power_symbols
            ),
            "power_symbols_normalized": len(
                journal.normalized_power_symbols
            ),
            "physical_references_normalized": len(
                journal.normalized_physical_references
            ),
            "used_project_footprints": len(journal.used_footprints),
            "schematic_only_excluded_from_board": len(
                {
                    item["reference"]
                    for item in journal.schematic_only_exclusions
                }
            ),
            "schematic_only_exclusion_instances": len(
                journal.schematic_only_exclusions
            ),
        },
        "pairs": journal.pairs,
        "pin_pad_incompatible": journal.incompatible,
        "quarantined_physical_pairs": journal.quarantined_physical,
        "non_physical_exclusions": journal.non_physical_exclusions,
        "annotated_power_symbols": journal.annotated_power_symbols,
        "normalized_power_symbols": journal.normalized_power_symbols,
        "normalized_physical_references": (
            journal.normalized_physical_references
        ),
        "normalized_footprint_ids": journal.normalized_footprint_ids,
        "generated_schematic_only_references": sorted(
            schematic_refs - board_refs
        ),
        "generated_pcb_only_references": sorted(board_refs - schematic_refs),
        "schematic_only_exclusions": journal.schematic_only_exclusions,
        "schematic_only_exclusion_errors": (
            journal.schematic_only_exclusion_errors
        ),
        "source_duplicate_references": {
            "schematic": duplicate_source_sch_refs,
            "pcb": duplicate_source_pcb_refs,
        },
        "used_project_footprints": sorted(journal.used_footprints),
        "validation": {
            "board_schematic_links": board_link_validation,
            "pcb_uuid_uniqueness": _remaining_duplicate_uuids(
                generated.board_path
            ),
            "schematic_uuid_uniqueness": {
                str(path.relative_to(output_dir)): _remaining_duplicate_uuids(
                    path
                )
                for path in generated.schematic_files
            },
        },
    }


# 加载源端关联，规范化生成工程的对象身份，再按确认的配对关系提交修改。
def reconcile_kicad_design(
    source: Path,
    design: dict[str, Any],
    output_dir: Path,
    footprint_dir: Path,
) -> dict[str, Any]:
    manifest = build_design_link_manifest(
        source,
        str(design["schematic_id"]),
        str(design["pcb_id"]),
    )
    source_digest = sha256(source.read_bytes()).hexdigest()
    project_namespace = uuid5(
        NAMESPACE_URL,
        f"jlc2kicad:{source_digest}:{design['schematic_id']}:{design['pcb_id']}",
    )
    catalog = _library_catalog(footprint_dir)
    reference_normalization = _normalize_generated_references_from_manifest(
        manifest, output_dir
    )
    if reference_normalization["status"] == "error":
        raise ValueError(
            "无法安全规范化重复位号: "
            + ", ".join(
                str(item.get("kind") or "unknown")
                for item in reference_normalization["errors"][:10]
            )
        )

    pairs_by_ref, duplicate_pair_refs, multi_unit_source_refs = _physical_pair_index(manifest)
    source_sch_by_ref, duplicate_source_sch_refs = _index_unique(
        manifest["schematic_components"], "designator"
    )
    source_pcb_by_ref, duplicate_source_pcb_refs = _index_unique(
        manifest["pcb_components"], "designator"
    )
    source_sch_groups = _group_records(manifest["schematic_components"], "designator")

    generated = _index_generated_design(output_dir)
    _validate_reference_uniqueness(
        generated,
        duplicate_pair_refs,
        multi_unit_source_refs,
    )
    journal = ReconcileJournal()
    _repair_special_symbols(output_dir, generated, journal)

    source_pcb_references = {
        str(item.get("designator") or "")
        for item in manifest["pcb_components"]
        if item.get("designator")
    }
    paired_refs = sorted(
        set(generated.schematic_locations)
        & set(generated.board_locations)
        & set(pairs_by_ref)
    )
    final_references = _normalized_physical_reference_map(
        paired_refs,
        generated,
    )
    for ref in paired_refs:
        _repair_physical_pair(
            reference=ref,
            final_reference=final_references[ref],
            symbol_locations=generated.schematic_locations[ref],
            footprint_range=generated.board_locations[ref][0],
            pair=pairs_by_ref[ref],
            output_dir=output_dir,
            project_namespace=project_namespace,
            catalog=catalog,
            generated=generated,
            journal=journal,
        )

    paired_ref_set = set(paired_refs)
    _repair_unpaired_board_footprints(
        paired_refs=paired_ref_set,
        source_pcb_by_ref=source_pcb_by_ref,
        project_namespace=project_namespace,
        catalog=catalog,
        generated=generated,
        journal=journal,
    )
    _repair_unpaired_schematic_symbols(
        paired_refs=paired_ref_set,
        source_sch_by_ref=source_sch_by_ref,
        source_sch_groups=source_sch_groups,
        source_pcb_references=source_pcb_references,
        output_dir=output_dir,
        project_namespace=project_namespace,
        catalog=catalog,
        generated=generated,
        journal=journal,
    )
    board_link_validation = _commit_reconciliation(generated, journal)
    return _build_reconcile_report(
        manifest=manifest,
        duplicate_source_sch_refs=duplicate_source_sch_refs,
        duplicate_source_pcb_refs=duplicate_source_pcb_refs,
        output_dir=output_dir,
        generated=generated,
        journal=journal,
        board_link_validation=board_link_validation,
    )


# 按实际使用情况清理项目封装库，并将保留封装的内部名称与文件名对齐。
def prune_footprint_library(
    footprint_dir: Path,
    used_footprints: Iterable[str],
    retain_all: bool = False,
) -> dict[str, Any]:
    used = set(used_footprints)
    before = sorted(footprint_dir.glob("*.kicad_mod"))
    removed: list[str] = []
    kept: list[str] = []
    internal_names_normalized: list[dict[str, str]] = []
    for path in before:
        if not retain_all and path.stem not in used:
            path.unlink()
            removed.append(path.name)
            continue
        text = path.read_text(encoding="utf-8")
        match = LIBRARY_FOOTPRINT_PATTERN.search(text)
        if match and match.group(1) != path.stem:
            old = match.group(1)
            text = LIBRARY_FOOTPRINT_PATTERN.sub(
                lambda item: item.group(0).replace(f'"{old}"', f'"{path.stem}"', 1),
                text,
                count=1,
            )
            path.write_text(text, encoding="utf-8")
            internal_names_normalized.append(
                {"file": path.name, "old": old, "new": path.stem}
            )
        kept.append(path.name)
    missing = sorted(
        f"{name}.kicad_mod"
        for name in used
        if not (footprint_dir / f"{name}.kicad_mod").is_file()
    )
    return {
        "policy": "retain_all" if retain_all else "used_only",
        "before_count": len(before),
        "kept_count": len(kept),
        "removed_count": len(removed),
        "missing_used_footprints": missing,
        "kept": kept,
        "removed": removed,
        "internal_names_normalized": internal_names_normalized,
    }
