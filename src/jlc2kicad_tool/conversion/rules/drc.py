from __future__ import annotations

from collections import defaultdict
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path, PurePosixPath
from typing import Any, Iterable
from zipfile import BadZipFile, ZipFile

from ...source.epro import EproError


SUPPORTED_SELECTOR_RULE_TYPES = {"3", "5", "10", "11"}
RULE_TYPE_NAMES = {
    "1": "clearance",
    "2": "other_clearance",
    "3": "track_width",
    "4": "blind_via",
    "5": "via_size",
    "6": "inner_plane",
    "7": "copper_region",
    "8": "paste_mask_expansion",
    "9": "solder_mask_expansion",
    "10": "differential_pair",
    "11": "net_length",
    "12": "routing_preferences",
}
SUPPORTED_SELECTOR_TYPES = {"NET", "NET_CLASS", "DIFF_PAIR", "EQ_LEN_GRP"}


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _positive(value: Any) -> bool:
    return _is_number(value) and value > 0


def _format_number(value: Any) -> str:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise EproError(f"无法解析 EPRO DRC 数值: {value!r}") from exc

    text = format(number.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _mil(value: Any, multiplier: int = 1) -> str:
    try:
        number = Decimal(str(value)) * multiplier
    except (InvalidOperation, ValueError) as exc:
        raise EproError(f"无法解析 EPRO DRC 长度: {value!r}") from exc
    return f"{_format_number(number)}mil"


def _sexpr_string(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _condition_literal(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _net_condition(net_names: Iterable[str]) -> str | None:
    unique = list(dict.fromkeys(name for name in net_names if name))
    if not unique:
        return None
    comparisons = [f"A.NetName == '{_condition_literal(name)}'" for name in unique]
    if len(comparisons) == 1:
        return comparisons[0]
    return "(" + " || ".join(comparisons) + ")"


def _min_positive(values: Any) -> float | None:
    found: list[float] = []

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)
        elif _positive(value):
            found.append(float(value))

    walk(values)
    return min(found) if found else None


def _range_arguments(
    minimum: Any,
    optimum: Any,
    maximum: Any,
    *,
    multiplier: int = 1,
) -> list[str]:
    result: list[str] = []
    for label, value in (("min", minimum), ("opt", optimum), ("max", maximum)):
        if _positive(value):
            result.append(f"({label} {_mil(value, multiplier)})")
    return result


def _constraint(name: str, arguments: Iterable[str]) -> str | None:
    args = list(arguments)
    if not args:
        return None
    return f"(constraint {name} {' '.join(args)})"


def _rule_constraints(rule_type: str, data: Any, *, allow_clearance_matrix: bool) -> tuple[list[str], list[str]]:
    constraints: list[str] = []
    notes: list[str] = []

    if rule_type == "1":
        if not allow_clearance_matrix:
            return [], ["clearance_matrix_selector_not_converted"]
        if not isinstance(data, list) or len(data) < 2:
            return [], ["invalid_clearance_rule"]
        minimum = _min_positive(data[1])
        if minimum is not None:
            constraints.append(f"(constraint clearance (min {_mil(minimum)}))")
            notes.append("clearance_matrix_collapsed_to_minimum")
        return constraints, notes

    if rule_type == "2":
        if not isinstance(data, dict):
            return [], ["invalid_other_clearance_rule"]
        hole_clearance = data.get("holeClearance")
        if _positive(hole_clearance):
            constraints.append(f"(constraint hole_to_hole (min {_mil(hole_clearance)}))")
        if _positive(data.get("deviceClearance")):
            notes.append("device_clearance_not_converted")
        if _positive(data.get("thru2SmdClearance")):
            notes.append("thru_to_smd_clearance_not_converted")
        return constraints, notes

    if rule_type == "3":
        if not isinstance(data, list) or len(data) < 4:
            return [], ["invalid_track_width_rule"]
        item = _constraint("track_width", _range_arguments(data[1], data[2], data[3]))
        return ([item] if item else []), notes

    if rule_type == "5":
        if not isinstance(data, dict):
            return [], ["invalid_via_size_rule"]
        diameter = _constraint(
            "via_diameter",
            _range_arguments(
                data.get("minRadius"),
                data.get("defRadius"),
                data.get("maxRadius"),
                multiplier=2,
            ),
        )
        hole = _constraint(
            "hole_size",
            _range_arguments(
                data.get("minInner"),
                data.get("defInner"),
                data.get("maxInner"),
                multiplier=2,
            ),
        )
        return [item for item in (diameter, hole) if item], notes

    if rule_type == "10":
        if not isinstance(data, list) or len(data) < 7:
            return [], ["invalid_differential_pair_rule"]
        width = _constraint("track_width", _range_arguments(data[1], data[2], data[3]))
        gap = _constraint("diff_pair_gap", _range_arguments(data[4], data[5], data[6]))
        if len(data) > 7 and _positive(data[7]):
            notes.append("differential_pair_tail_value_not_converted")
        return [item for item in (width, gap) if item], notes

    if rule_type == "11":
        if not isinstance(data, dict):
            return [], ["invalid_net_length_rule"]
        length = _constraint(
            "length",
            _range_arguments(data.get("netLenMin"), None, data.get("netLenMax")),
        )
        return ([length] if length else []), notes

    return [], ["unsupported_rule_type"]


def _read_pcb_records(source: Path, pcb_id: str) -> tuple[str, list[list[Any]]]:
    if not source.is_file():
        raise EproError(f"EPRO 文件不存在: {source}")

    try:
        with ZipFile(source) as archive:
            candidates = [
                name
                for name in archive.namelist()
                if not name.endswith("/")
                and PurePosixPath(name.replace("\\", "/")).suffix.lower() == ".epcb"
                and PurePosixPath(name.replace("\\", "/")).stem == pcb_id
            ]
            if not candidates:
                raise EproError(f"EPRO 中未找到 PCB/{pcb_id}.epcb")
            member = candidates[0]
            text = archive.read(member).decode("utf-8")
    except BadZipFile as exc:
        raise EproError(f"不是有效的 EPRO/ZIP 文件: {source}") from exc
    except UnicodeDecodeError as exc:
        raise EproError(f"EPRO PCB 文档不是 UTF-8: {pcb_id}") from exc

    records: list[list[Any]] = []
    relevant_prefixes = ('["NET"', '["RULE"', '["RULE_SELECTOR"', '["REGION"', '["POUR"', '["FILL"')
    for line_number, line in enumerate(text.splitlines(), start=1):
        if not line.startswith(relevant_prefixes):
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise EproError(f"{member}:{line_number} 的 DRC/网络记录无法解析: {exc}") from exc
        if isinstance(record, list) and record:
            records.append(record)
    return member, records


def _memberships(records: Iterable[list[Any]]) -> dict[str, dict[str, list[str]]]:
    result: dict[str, dict[str, list[str]]] = {
        "NET_CLASS": defaultdict(list),
        "DIFF_PAIR": defaultdict(list),
        "EQ_LEN_GRP": defaultdict(list),
    }
    for row in records:
        if row[0] != "NET" or len(row) < 2 or not isinstance(row[1], str):
            continue
        net_name = row[1]
        for selector_type, index in (("NET_CLASS", 2), ("DIFF_PAIR", 5), ("EQ_LEN_GRP", 7)):
            if len(row) > index and isinstance(row[index], str) and row[index]:
                result[selector_type][row[index]].append(net_name)
    return result


def _selector_condition(
    target: Any,
    memberships: dict[str, dict[str, list[str]]],
) -> tuple[str | None, dict[str, Any]]:
    details: dict[str, Any] = {"target": target}
    if not isinstance(target, list) or not target:
        return None, details

    if isinstance(target[0], list):
        if (
            len(target) == 2
            and all(isinstance(item, list) and len(item) >= 2 and item[0] == "NET" for item in target)
        ):
            left = _condition_literal(str(target[0][1]))
            right = _condition_literal(str(target[1][1]))
            condition = (
                f"((A.NetName == '{left}' && B.NetName == '{right}') || "
                f"(A.NetName == '{right}' && B.NetName == '{left}'))"
            )
            details["selector_type"] = "NET_PAIR"
            details["members"] = [str(target[0][1]), str(target[1][1])]
            return condition, details
        return None, details

    if len(target) < 2 or not isinstance(target[0], str):
        return None, details

    selector_type = target[0]
    selector_name = str(target[1])
    details["selector_type"] = selector_type
    details["selector_name"] = selector_name
    if selector_type == "NET":
        details["members"] = [selector_name]
        return _net_condition([selector_name]), details
    if selector_type in SUPPORTED_SELECTOR_TYPES:
        members = list(memberships[selector_type].get(selector_name, []))
        details["members"] = members
        return _net_condition(members), details
    return None, details


def _render_rule(name: str, constraints: Iterable[str], condition: str | None = None) -> str:
    lines = [f"(rule {_sexpr_string(name)}"]
    if condition:
        lines.append(f"  (condition {_sexpr_string(condition)})")
    lines.extend(f"  {item}" for item in constraints)
    lines.append(")")
    return "\n".join(lines)


def plan_annular_alignment(records, board_rules):
    """Express source via limits without inheriting KiCad's pad-annulus floor."""
    rules=[r for r in records if r[0]=='RULE']
    key='min_via_annular_width'
    if key in board_rules and board_rules[key]!=0:
        return {'status':'blocked','reason':'explicit_board_annulus_setting_requires_provenance'}
    if any(len(r)!=5 or str(r[1]) not in RULE_TYPE_NAMES for r in rules):
        return {'status':'blocked','reason':'unverified_source_constraint_family'}
    overrides=[r for r in records if r[0]=='RULE_SELECTOR' and len(r)==4 and isinstance(r[3],dict) and '5' in r[3]]
    defaults=[r for r in rules if str(r[1])=='5' and r[3]==1]
    if overrides or len(defaults)!=1 or not isinstance(defaults[0][4],dict):
        return {'status':'blocked','reason':'via_rule_scope_or_default_not_verified'}
    rule,=defaults
    data=rule[4]
    groups=(('minRadius','defRadius','maxRadius'),('minInner','defInner','maxInner'))
    if data.get('unit') not in ('mil','mm'):
        return {'status':'blocked','reason':'unknown_V2_via_display_unit'}
    bounds=[]
    for fields in groups:
        values=[data.get(k) for k in fields]
        if not all(_positive(v) for v in values):
            return {'status':'blocked','reason':'invalid_RULE_5_radius_range'}
        scaled=[Decimal(str(v))*Decimal('.0508') for v in values]
        if not all(d.is_finite() for d in scaled) or not scaled[0]<=scaled[1]<=scaled[2]:
            return {'status':'blocked','reason':'invalid_RULE_5_radius_range'}
        bounds.append([float(d) for d in scaled])
    constraints,_=_rule_constraints('5',data,allow_clearance_matrix=False)
    name=f'EPRO default via_size: {rule[2]}'
    return {'status':'verified','source_rule':rule,'board_change':{key:0},
            'via_rule_name':name,'via_rule_text':_render_rule(name,constraints,"A.Type == 'Via'"),
            'outer_diameter_mm':bounds[0],'drill_diameter_mm':bounds[1],
            'basis':'V2 RULE 5 radius fields ×2; recognized source rule families have no independent pad annulus'}


def convert_epro_drc(
    source: str | Path,
    pcb_id: str,
    output_dir: str | Path,
    *,
    base_name: str = "project",
    defer_matrix: bool = False,
) -> dict[str, Any]:
    source_path = Path(source).expanduser().resolve()
    destination = Path(output_dir).expanduser().resolve()
    destination.mkdir(parents=True, exist_ok=True)
    member, records = _read_pcb_records(source_path, pcb_id)

    rule_rows = [row for row in records if row[0] == "RULE" and len(row) >= 5]
    selector_rows = [row for row in records if row[0] == "RULE_SELECTOR" and len(row) >= 4]
    rule_index: dict[tuple[str, str], list[Any]] = {}
    default_rules: list[list[Any]] = []
    for row in rule_rows:
        rule_type = str(row[1])
        rule_name = str(row[2])
        state = int(row[3]) if _is_number(row[3]) else 0
        if state == 2:
            continue
        rule_index[(rule_type, rule_name)] = row
        if state == 1:
            default_rules.append(row)

    generated: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    rendered_rules: list[str] = []
    matrix_audit=[]
    board_settings={}

    for row in default_rules:
        rule_type = str(row[1])
        rule_name = str(row[2])
        if rule_type=='1' and not defer_matrix:
            from .epro_matrix import map_matrix
            matrix=map_matrix(row)
            if sum(str(r[1])=='1' for r in default_rules)!=1:
                matrix.update(status='skipped',reason='conflicting_default_matrices',rules=[],board_settings={})
                for cell in matrix['cells']:cell.update(status='skipped',reason='conflicting_default_matrices')
            matrix_audit.append(matrix)
            if matrix['status']=='success':
                board_settings.update(matrix['board_settings'])
                for cell in matrix['rules']:
                    constraints=[f"(constraint {cell['constraint']} (min {cell['target_mm']}mm))"]
                    rendered_rules.append(_render_rule(cell['name'],constraints,cell['condition']))
                    generated.append(dict(cell,kind='default_matrix_cell',rule_type='1',rule_name=rule_name,constraints=constraints))
                skipped.extend(dict(cell,kind='matrix_cell',rule_name=rule_name) for cell in matrix['cells'] if cell['status']=='skipped')
            else:skipped.append(dict(kind='default_rule',rule_type='1',rule_name=rule_name,reason=matrix['reason']))
            continue
        if rule_type not in {"1", "2", "3", "5", "10", "11"}:
            skipped.append(
                {
                    "kind": "default_rule",
                    "rule_type": rule_type,
                    "rule_name": rule_name,
                    "reason": "unsupported_rule_type",
                }
            )
            continue
        constraints, notes = _rule_constraints(
            rule_type,
            row[4],
            allow_clearance_matrix=(rule_type == "1"),
        )
        if not constraints:
            skipped.append(
                {
                    "kind": "default_rule",
                    "rule_type": rule_type,
                    "rule_name": rule_name,
                    "reason": notes[0] if notes else "empty_rule",
                }
            )
            continue
        condition = "A.inDiffPair('*')" if rule_type == "10" else "A.Type == 'Via'" if rule_type == "5" else None
        output_name = f"EPRO default {RULE_TYPE_NAMES.get(rule_type, rule_type)}: {rule_name}"
        rendered_rules.append(_render_rule(output_name, constraints, condition))
        generated.append(
            {
                "name": output_name,
                "kind": "default_rule",
                "rule_type": rule_type,
                "rule_name": rule_name,
                "condition": condition,
                "constraints": constraints,
                "notes": notes,
            }
        )

    memberships = _memberships(records)
    ordered_selectors = sorted(
        enumerate(selector_rows),
        key=lambda item: (
            -(int(item[1][2]) if _is_number(item[1][2]) else 999),
            item[0],
        ),
    )
    seen_rules: set[tuple[str, tuple[str, ...]]] = set()
    for source_index, row in ordered_selectors:
        target = row[1]
        order = int(row[2]) if _is_number(row[2]) else None
        assignments = row[3] if isinstance(row[3], dict) else {}
        condition, selector_details = _selector_condition(target, memberships)
        if condition is None:
            if assignments:
                skipped.append(
                    {
                        "kind": "selector",
                        "selector": selector_details,
                        "rule_order": order,
                        "reason": "unsupported_or_empty_selector",
                    }
                )
            continue

        constraints: list[str] = []
        notes: list[str] = []
        sources: list[dict[str, str]] = []
        for raw_type, raw_name in assignments.items():
            rule_type = str(raw_type)
            rule_name = str(raw_name)
            if rule_type not in SUPPORTED_SELECTOR_RULE_TYPES:
                skipped.append(
                    {
                        "kind": "selector_assignment",
                        "selector": selector_details,
                        "rule_order": order,
                        "rule_type": rule_type,
                        "rule_name": rule_name,
                        "reason": (
                            "clearance_matrix_selector_not_converted"
                            if rule_type == "1"
                            else "unsupported_rule_type"
                        ),
                    }
                )
                continue
            definition = rule_index.get((rule_type, rule_name))
            if definition is None:
                skipped.append(
                    {
                        "kind": "selector_assignment",
                        "selector": selector_details,
                        "rule_order": order,
                        "rule_type": rule_type,
                        "rule_name": rule_name,
                        "reason": "missing_rule_definition",
                    }
                )
                continue
            mapped, mapped_notes = _rule_constraints(
                rule_type,
                definition[4],
                allow_clearance_matrix=False,
            )
            if rule_type == '5' and mapped:
                scoped = f"({condition}) && A.Type == 'Via'"
                name = f'EPRO via selector {source_index + 1}: {rule_name}'
                rendered_rules.append(_render_rule(name, mapped, scoped))
                generated.append(dict(name=name, kind='selector', selector=selector_details,
                    rule_order=order, source_rules=[{'rule_type':rule_type,'rule_name':rule_name}],
                    condition=scoped, constraints=mapped, notes=mapped_notes))
                continue
            constraints.extend(mapped)
            notes.extend(mapped_notes)
            sources.append({"rule_type": rule_type, "rule_name": rule_name})

        if not constraints:
            continue
        signature = (condition, tuple(constraints))
        if signature in seen_rules:
            continue
        seen_rules.add(signature)
        selector_type = selector_details.get("selector_type", "selector")
        selector_name = selector_details.get("selector_name") or "-".join(
            selector_details.get("members") or []
        )
        output_name = f"EPRO {selector_type} {selector_name} [{source_index + 1}]"
        rendered_rules.append(_render_rule(output_name, constraints, condition))
        generated.append(
            {
                "name": output_name,
                "kind": "selector",
                "selector": selector_details,
                "rule_order": order,
                "source_rules": sources,
                "condition": condition,
                "constraints": constraints,
                "notes": notes,
            }
        )

    dru_path = destination / f"{base_name}.kicad_dru"
    dru_text = (
        "(version 1)\n\n"
        "# Generated from JLCEDA/EasyEDA Pro V2 rules by jlc2kicad.\n"
        "# Values use the EPRO V2 internal mil scale, matching KiCad's native importer.\n\n"
        + "\n\n".join(rendered_rules)
        + ("\n" if rendered_rules else "")
    )
    dru_path.write_text(dru_text, encoding="utf-8")

    # The verified ten-row matrix layout is separate from still-unverified
    # selector scope and RULE 6/7 payload fields. Audit inactive definitions too.
    if not defer_matrix:
        from .epro_matrix import map_matrix
        for row in rule_rows:
            if str(row[1])!='1' or any(m['source_rule']==row for m in matrix_audit):continue
            matrix=map_matrix(row)
            refs=[s[1] for s in selector_rows if isinstance(s[3],dict) and str(s[3].get('1',''))==str(row[2])]
            reason='selector_matrix_scope_not_implemented' if refs else 'inactive_unreferenced_rule'
            matrix.update(status='skipped',reason=reason,rules=[],board_settings={},referenced_by=refs)
            for cell in matrix['cells']:cell.update(status='skipped',reason=reason)
            matrix_audit.append(matrix)
    mapping_audit = []
    for row in rule_rows:
        typ = str(row[1])
        if typ in {"1", "6", "7", "8", "9"}:
            if typ=='1' and not defer_matrix:
                matrix=next(m for m in matrix_audit if m['source_rule']==row)
                mapping_audit.append({'rule_type':typ,'rule_name':row[2],'source_state':row[3],
                    'source_value':row[4],'status':matrix['status'],'target_setting':matrix['board_settings'],
                    'reason':matrix.get('reason','per_cell_mapping_and_skips_in_matrix_cells'),
                    'basis':[matrix['basis']],'source_semantics_verified':matrix['status']=='success'})
                continue
            mapping_audit.append({
                "rule_type": typ, "rule_name": row[2], "source_state": row[3],
                "source_value": row[4], "status": "skipped",
                "target_setting": None,
                "reason": ("matrix_object_index_and_scope_not_defined; legacy_minimum_policy_unchanged"
                           if typ == "1" else "payload_field_semantics_not_defined"),
                "basis": ["Official V2.2 pcb.pdf RULE: rule type and payload are editor-defined",
                          "KiCad 10.0.6 pcb_io_easyedapro_parser.cpp RULE branch parses only 1/3; type 1 scans minimum"],
                "source_semantics_verified": False,
            })
    report = {
        "schema": "jlc2kicad-drc-conversion/v1",
        "mapping_audit": mapping_audit,
        "matrix_cells": matrix_audit,
        "matrix_board_settings": board_settings,
        "matrix_policy": "deferred_for_same_conversion_baseline" if defer_matrix else "object_pair_cells",
        "source_object_audit": [
            {"record_type": row[0], "source_id": row[1], "source_value": row,
             "status": "native_mapping_recorded" if row[0] == "POUR" else "skipped",
             "target_setting": {"native_priority": 500-row[7]} if row[0] == "POUR" and isinstance(row[7], int) else None,
             "basis": ("V2.2 POUR field 8 priority; 10.0.6 parser SetAssignedPriority(500-fillOrder); not an object identity assertion"
                       if row[0] == "POUR" else "10.0.6 FILL imports bounding-box zone with fixed priority 500; FILL is not POUR"
                       if row[0] == "FILL" else "V2.2 REGION flags; detailed source/target matching in region_audit"),
             "reason": "No speculative priority reassignment or geometry change"}
            for row in records if row[0] in {"REGION", "POUR", "FILL"}
        ],
        "status": "success",
        "source": str(source_path),
        "pcb_id": pcb_id,
        "pcb_member": member,
        "output": str(dru_path),
        "units": {
            "source_numeric_scale": "mil",
            "output_suffix": "mil",
            "note": "The EPRO V2 numeric scale is used even when a rule's display-unit field says mm.",
        },
        "source_counts": {
            "rules": len(rule_rows),
            "selectors": len(selector_rows),
            "nets": sum(1 for row in records if row[0] == "NET"),
        },
        "generated_rule_count": len(generated),
        "generated_rules": generated,
        "skipped_count": len(skipped),
        "skipped": skipped,
        "scope": {
            "default_rules": ["minimum_clearance", "hole_to_hole", "track_width", "via_size", "differential_pair", "net_length"],
            "selector_rules": ["track_width", "via_size", "differential_pair", "net_length"],
            "selectors": ["NET", "NET_CLASS", "DIFF_PAIR", "EQ_LEN_GRP"],
            "excluded": [
                "clearance_matrix_selectors",
                "regions",
                "copper_pours",
                "blind_buried_via_policy",
                "paste_mask",
                "solder_mask",
                "plane_rules",
                "routing_preferences",
            ],
        },
    }
    report_path = destination / "drc-conversion-report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    report["report"] = str(report_path)
    return report
