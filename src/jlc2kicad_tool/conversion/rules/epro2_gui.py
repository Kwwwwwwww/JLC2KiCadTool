"""Present an already resolved EPRO2 plan in KiCad 10.0.6's design rule tree."""
from __future__ import annotations

from itertools import groupby
import json
from decimal import Decimal, InvalidOperation

from .drc import _sexpr_string
from .epro2_emit import constraint_clause
from .epro2_gui_pours import combine_zone_definitions
from .epro2_model import RULE_TYPES
from ...source.epro2 import Epro2Error

# Verified against KiCad 10.0.6's panel matcher and visible tree parents.
_SUPPORTED = {"clearance", "edge_clearance", "hole_clearance", "hole_to_hole", "zone_connection",
              "track_width", "length", "skew", "diff_pair_gap", "via_diameter", "hole_size", "annular_width"}

# The source planner establishes semantics before this presentation pass.
# These native length constraints also have a lossless textual representation.
_NATIVE_LENGTHS = {
    "thermal_spoke_width", "thermal_relief_gap", "creepage", "courtyard_clearance",
    "silk_clearance", "text_height", "text_thickness", "track_segment_length",
    "connection_width", "solder_mask_expansion", "solder_mask_sliver",
    "solder_paste_abs_margin", "diff_pair_uncoupled", "physical_clearance",
    "physical_hole_clearance",
}


def _validate_native_fallback(row):
    kind = row["constraint"]
    if row.get('footprint_via_carrier'):
        from .epro2_footprint_vias import valid_carrier_rule
        if valid_carrier_rule(row):return
        raise Epro2Error('unverified source footprint VIA carrier rule')
    if kind == 'disallow':
        from .epro2_footprint_regions import valid_region_rule
        if valid_region_rule(row):
            return
        raise Epro2Error(f"unverified footprint REGION prohibition for {row['name']}")
    if kind == 'min_resolved_spokes':
        from .epro2_thermal_spokes import valid_spoke_floor
        if valid_spoke_floor(row):
            return
        raise Epro2Error(f"unverified source thermal spoke count for {row['name']}")
    if kind == 'assertion':
        guard=row.get('rect_slot_geometry_guard')
        boundary=row.get('boundary_geometry_guard')
        verified_rect=(isinstance(guard,dict) and isinstance(guard.get('source_id'),str)
                       and type(guard.get('edge')) is int and guard['edge'] in (1,2,3,4))
        verified_boundary=(isinstance(boundary,dict) and boundary.get('schema')==1
                           and isinstance(boundary.get('root_group'),str) and bool(boundary['root_group'])
                           and type(boundary.get('objects')) is int and boundary['objects']>0)
        if (row.get('type')=='SAFE' and row.get('status')=='TARGET_MAPPING_GUARD'
                and (verified_rect or verified_boundary)
                and isinstance(row.get('condition'),str) and row['condition'].strip()
                and set(row.get('bounds',{}))=={'expression'}
                and isinstance(row['bounds']['expression'],str) and row['bounds']['expression'].strip()):
            return
        raise Epro2Error(f"unverified target mapping assertion for {row['name']}")
    if (kind not in _NATIVE_LENGTHS
            or kind in ("thermal_spoke_width", "thermal_relief_gap") and row["type"] not in ("PLANE", "COPPER")
            or row["type"] not in RULE_TYPES or row["status"] not in ("MAPPED", "MAPPED_SEMANTICS_INFERRED")):
        raise Epro2Error(f"no verified native representation for {row['name']}: {kind}")
    bounds = row["bounds"]
    try:
        numeric = isinstance(bounds, dict) and bool(bounds) and bounds.keys() <= {"min", "opt", "max"} and all(
            Decimal(str(value)).is_finite() for value in bounds.values())
    except InvalidOperation:
        numeric = False
    if not numeric:
        raise Epro2Error(f"invalid numeric bounds for {row['name']}: {bounds}")

_OBJECTS_ZH = ("走线", "贴片焊盘", "通孔焊盘", "贴片测试点", "通孔测试点", "过孔",
               "填充或泪滴", "铺铜或内电层", "槽区域", "铜层线条", "文本或图像", "板边", "钻孔")


def _number(number):
    return format(Decimal(str(number)).normalize(), "f")


def _scope(row):
    zones = row.get("gui_zones")
    if zones:
        return f"{len(zones)} zones [{zones[0]}]"
    return row.get("source_scope") or ""


def _rule_title(row):
    scope = " | ".join(str(x) for x in (row["source_rule"], row["layer"] or "All layers", _scope(row)) if x)
    if row.get('compiled_matrix'):
        return f"SAFE matrix {row['constraint']} | {scope} | {row['name']}"
    if row.get("source_types") and row.get("cell") and row["type"] == "SAFE":
        pair = " / ".join(row["source_types"])
        val = _number(row["target_mm"] if row.get("edge_band") else row["bounds"]["min"])
        return f"{pair} >= {val} mm | {scope}"
    if row["constraint"] == "zone_connection":
        pad = {"sglPad": "SMD pad", "mulPad": "PTH pad"}.get(row["field"].partition(".")[0], "Pad")
        return f"{pad} to zone | {row['bounds']['style']} | {scope}"
    if row["constraint"] == "track_width" and set(row["bounds"]) == {"min", "opt", "max"}:
        vals = " / ".join(_number(row["bounds"][k]) for k in ("min", "opt", "max"))
        # The old name may include a network selector in addition to its layer.
        return f"Track width {vals} mm | {row['name']}"
    return row["name"]

def _value(value):
    return json.dumps(value, ensure_ascii=False, separators=(", ", ": "), default=str)


def _comment(line):
    # The GUI counts parentheses and quotes even inside comments. A JSON string
    # protects arbitrary source text, including CR/LF, as one balanced line.
    # Some 10.0.6 Windows builds narrow the entire file through a Chinese
    # code page before tokenizing, including comments. Preserve out-of-range
    # characters as escapes; the coverage JSON retains the literal spelling.
    line = str(line).encode("gbk", errors="backslashreplace").decode("gbk")
    if any(char in line for char in '()"\\\r\n') or any(ord(char) < 32 for char in line):
        line = _value(line)
    return "  # " + line


def _name(label, index):
    # The loader searches for literal names, and finds the first '(' when
    # extracting a Custom rule body. Its parser also uses the current locale
    # for rule names. The original spelling remains in the Unicode comment.
    if label.isascii() and label.isprintable() and not any(c in label for c in '()"\\'):
        return label
    readable = "".join(c if c.isascii() and c.isprintable() and c not in '()"\\'
                       else f"~{ord(c):X}~" for c in label)
    return f"{readable} [{index}]"


def _thermal_groups(block):
    # KiCad applies these three independent constraint kinds to the same objects.
    # Keep the original priority of every kind and leave other connection styles alone.
    def scope(row):
        branch = row["field"].rpartition(".")[0]
        return row["condition"], row["layer"], branch

    fields = (("zone_connection", "connType"), ("thermal_spoke_width", "spoWidth"),
              ("thermal_relief_gap", "spoSpac"))
    for (condition, layer, branch), members in groupby(block, scope):
        members = list(members)
        signature = tuple((r["constraint"], r["field"].rpartition(".")[2]) for r in members)
        first = members[0]
        if (signature == fields and condition and layer and branch.partition(".")[0] in ("mulPad", "sglPad")
                and first.get("source_scope") and first.get("source_rule") and first.get("source_line")
                and all(not r.get("source_scope") or r["source_scope"] == first["source_scope"] for r in members)
                and first.get("source_value") == "DIVERGENCE" and first["bounds"] == {"style": "thermal_reliefs"}
                and all(r["status"] == "MAPPED" for r in members)
                and all(set(r["bounds"]) == {"min"} for r in members[1:])):
            yield members
        else:
            yield from ([row] for row in members)


def _groups(items):
    """Only commute different constraint kinds. Preserve order within each kind."""
    for source, block in groupby(items, lambda r: (r["type"], r["source_line"], r["source_rule"],
                                                   r["constraint"] == "annular_width",bool(r.get('footprint_via_carrier')))):
        block = list(block)
        if source[0] == "COPPER":
            yield from _thermal_groups(block)
            continue
        if source[0] != "RADIUS" or source[3] or source[4]:
            yield from ([row] for row in block)
            continue
        kinds = ("via_diameter", "hole_size")
        by_kind = [[r for r in block if r["constraint"] == k] for k in kinds]
        scope = lambda r: (r["condition"], r["layer"])
        if (sum(map(len, by_kind)) != len(block) or not by_kind[0]
                or list(map(scope, by_kind[0])) != list(map(scope, by_kind[1]))):
            raise Epro2Error(f"GUI Via style requires matching outer and drill scopes at source line {source[1]}")
        yield from zip(*by_kind)


def _source_lines(rule, row_types):
    yield f"源行 {rule['source_line']} ｜ {rule['type']} / {rule['name']} ｜ {rule['status']}"
    yield f"默认规则 = {rule['default']}"
    for key, val in rule["source_fields"].items():
        if key == "safeSpacing" and isinstance(val, list):
            for layer in val:
                yield "safeSpacing " + _value({k: v for k, v in layer.items() if k != "content"})
                matrix = layer["content"]
                width = max([3] + [len(str(v)) for cells in matrix for v in cells])
                yield "SAFE / mil    " + " ".join(str(i).rjust(width) for i in range(len(matrix)))
                for idx, cells in enumerate(matrix):
                    values = " ".join(str(v).rjust(width) for v in cells)
                    yield f"row {idx:<2}        {values}    {_OBJECTS_ZH[idx]}"
                yield "行列编号 · " + " · ".join(f"{i} {label}" for i, label in enumerate(_OBJECTS_ZH[:len(matrix)]))
        else:
            yield f"{key} = {_value(val)}"
    if rule.get("matrix_cells"):
        yield "矩阵行列顺序 = " + " / ".join(row_types)
        for status, cells in groupby(sorted(rule["matrix_cells"], key=lambda c: c["status"]), lambda c: c["status"]):
            yield status + " ｜ " + ", ".join(c["field"] for c in cells)
    for row in rule["fields"]:
        if "constraint" not in row:
            yield f"{row['field']} ｜ {row['status']} ｜ {row.get('reason', '')}"
            if "target" in row:
                yield f"  KiCad {row['target']} = {_value(row.get('target_mm', row.get('source_value')))}"
    if rule.get("reason"):
        yield rule["reason"]


def matrix_tables(report):
    """Source-unit tables for the active SAFE definitions, in original row order."""
    lines = ["## 电气间距矩阵", "",
             "表内数值为源定义的 mil。上下三角对应同一对象对。"
             "KiCad 中打开 Electrical → Clearance → Minimum clearance 查铜间距，"
             "Copper to edge clearance 查板边，Electrical → Copper to hole clearance 查钻孔到铜。"
             "映射状态与未支持单元的原因见后面的约束映射。", ""]
    for record in report["rules"]:
        if record["type"] != "SAFE" or not any("constraint" in r for r in record["fields"]):
            continue
        for layer in record["source_fields"].get("safeSpacing", []):
            matrix = layer["content"]
            labels = _OBJECTS_ZH[:len(matrix)]
            scope = "全部适用层" if record["source_fields"].get("isForAll") == "ALL" else "分层定义"
            lines.extend([f"### {record['name']} · {scope} · 源层号 {layer['layerId']} · 源行 {record['source_line']}", "",
                          "| 对象 | " + " | ".join(labels) + " |", "| --- " * (1 + len(labels)) + "|"])
            for i, values in enumerate(matrix):
                cells = [str(v) for v in values] + [""] * (len(labels) - len(values))
                lines.append("| " + labels[i] + " | " + " | ".join(cells) + " |")
            lines.append("")
    return lines


def _reference_records(report, objects):
    # Keep the electrical tree for executable definitions. One reference
    # per source family is enough to inspect all its records in Custom.
    for kind, records in groupby(sorted(report["rules"], key=lambda r: r["type"]), lambda r: r["type"]):
        yield f"RULE {kind}", (line for record in records for line in _source_lines(record, report["row_types"]))
    for section, key in (("Selector", "selectors"), ("Zone", "pours"), ("Board setting", "board_constraints")):
        if report[key]:
            yield section, (_value(row) for row in report[key])
    areas = [a for a in objects if a.get("target") == "keepout rule area"]
    if areas:
        yield "Rule areas", (_value(area) for area in areas)
    for key in ("schema_diagnostics", "source_adaptations", "via_size_comparison", "layer_physical", "issues"):
        data = report.get(key)
        if data:
            yield key, (_value(rec) for rec in (data if isinstance(data, list) else [data]))


def render_graphical_rules(items, report, objects=(), *, shadow=None):
    """Return the DRU and a cross-reference from each original executable rule."""
    lines = ["(version 1)", ""]
    aliases = {}
    names = set()
    def begin(label):
        name = _name(label, len(names) + 1)
        if name in names:
            raise Epro2Error(f"duplicate GUI rule name: {name}")
        names.add(name)
        lines.append(f"(rule {_sexpr_string(name)}")
        return name

    for group in _groups(combine_zone_definitions(items, report, shadow=shadow)):
        first = group[0]
        for row in group:
            if row["constraint"] not in _SUPPORTED and not row.get("edge_band"):
                _validate_native_fallback(row)
            if row["constraint"] in ("via_diameter", "hole_size") and len(group) != 2 and not row.get('footprint_via_carrier'):
                raise Epro2Error(f"no verified GUI panel for {row['name']}")
        label = _rule_title(first) + (" + drill" if len(group) == 2 else "")
        if label in names:
            label += f" [entry {len(names) + 1}]"
        name = begin(label)
        if shadow is not None:
            shadow.record_block(name, group)
        if first["layer"]:
            lines.append(f"  (layer {_sexpr_string(first['layer'])})")
        if first["condition"]:
            lines.append(f"  (condition {_sexpr_string(first['condition'])})")
        for row in group:
            for original in row.get("gui_members", [row["name"]]):
                if original in aliases:
                    raise Epro2Error(f"duplicate original rule: {original}")
                aliases[original] = name
            lines.append("  " + constraint_clause(row))
        for row in group:
            if row.get('compiled_matrix'):
                lines.append(_comment(f"同值矩阵组合：{row['compiled_matrix']['cells']}；逐格来源见规则覆盖报告。"))
            elif row["type"] == "SAFE" and row.get("cell"):
                pair = " 与 ".join(_OBJECTS_ZH[i] for i in row["cell"])
                minimum = row["target_mm"] if row.get("edge_band") else row["bounds"]["min"]
                lines.append(_comment(f"{pair} · 最小 {_number(minimum)} mm · 源值 {row['source_value']} mil"
                                      f" · {row['source_rule']} · {row['layer'] or '全部适用层'}"))
            if row.get("gui_zones"):
                lines.append(_comment("适用铺铜 = " + ", ".join(row["gui_zones"])))
            if row.get('boundary_geometry_guard'):
                lines.append(_comment('源板边映射检查：参考边或实际板边被改动后须重新转换；删除对象另由读回校验检查。'))
                continue
            lines.append(_comment(f"{row['name']} ｜ 源行 {row['source_line']} ｜ {row['field']} = {_value(row['source_value'])}"))
            lines.append(_comment(f"{row['status']} ｜ {row['constraint']} = {_value(row['bounds'])}"))
        for field in ("condition", "layer"):
            if first[field] and not first[field].isascii():
                lines.append(_comment(f"{field} = {first[field]}"))
        lines.extend((")", ""))
    count = len(names)
    for idx, (label, comments) in enumerate(_reference_records(report, objects), 1):
        begin(f"INFO {idx} {label}")
        lines.append('  (condition "1 == 0")')
        lines.append(_comment("资料条目，无 DRC 检查。 " + label))
        lines.extend(_comment(line) for line in comments)
        lines.extend((")", ""))
    return "\n".join(lines), {"active_rules": count, "reference_entries": len(names) - count, "rule_names": aliases}
