"""Write a checked EPRO2 rule plan and its coverage to a transaction candidate."""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict
import json
from pathlib import Path

from ...kicad.kicad_document import S, nodes, one, set_value, value
from ...source.epro2 import Epro2Error
from .drc import _sexpr_string
from .epro2_map import ROW_TYPES, mm
from .epro2_model import Safe, closed_testpoint_paste


# Defaults of a missing board.design_settings.rules field, registered by
# KiCad 10.0.6 board_design_settings.cpp using include/board_design_settings.h.
KICAD_BOARD_DEFAULTS = {
    "min_clearance": 0, "min_connection": 0, "min_track_width": .2,
    "min_via_annular_width": .5, "min_via_diameter": .5, "min_through_hole_diameter": .3,
    "min_microvia_diameter": .2, "min_microvia_drill": .1, "min_hole_to_hole": .25,
    "min_hole_clearance": .25, "min_silk_clearance": 0, "min_groove_width": 0,
    "min_resolved_spokes": 2, "min_text_height": .8, "min_text_thickness": .08,
    "min_copper_edge_clearance": .5,
}


def constraint_clause(item):
    bounds = item["bounds"]
    if item['constraint'] == 'min_resolved_spokes':
        if (set(bounds) != {'count'} or type(bounds['count']) is not int
                or not 0 <= bounds['count'] <= 4):
            raise Epro2Error('min_resolved_spokes requires one integer count in 0..4')
        return f"(constraint min_resolved_spokes {bounds['count']})"
    if item['constraint']=='assertion':
        if set(bounds)!={'expression'} or not bounds['expression']:
            raise Epro2Error('assertion requires one nonempty expression')
        return f"(constraint assertion {_sexpr_string(bounds['expression'])})"
    arguments = bounds["style"] if "style" in bounds else " ".join(
        f"({bound} {val}mm)" for bound, val in bounds.items())
    return f"(constraint {item['constraint']} {arguments})"


def render_rules(plan):
    """Only epro2 rules are rendered. A stale V2 rule cannot win by order."""
    result = ["(version 1)", ""]
    names = Counter(item["name"] for item in plan.rules)
    if any(count > 1 for count in names.values()):
        raise Epro2Error("generated KiCad rule names are not unique")
    for item in plan.rules:
        source = _sexpr_string(item["source_rule"])
        field = item["field"].replace("\r", " ").replace("\n", " ")
        original = f" = {item['source_mil']} mil" if item.get("edge_band") else ""
        source_kind = 'REGION' if item['type'] == 'REGION' else f"RULE {item['type']}"
        result.extend((f"# Source epro2 {source_kind} {source} {field}{original} (line {item['source_line']}).",
                       f"(rule {_sexpr_string(item['name'])}"))
        layer, condition = item["layer"], item["condition"]
        if layer:
            result.append(f"  (layer {_sexpr_string(layer)})")
        if condition:
            result.append(f"  (condition {_sexpr_string(condition)})")
        result.extend(("  " + constraint_clause(item), ")", ""))
    return "\n".join(result)


def _uniform_defaults(values, field):
    options = {getattr(row, field) for row in values}
    if len(options) != 1:
        raise Epro2Error(f"KiCad Default network class cannot inherit several different {field} values")
    return options.pop()


def _board_constraints(project, plan, model):
    default = {r.kind: r.context for r in model.rules if r.default}
    required = {"SAFE", "TRACK", "RADIUS", "DIFFER_ENTAIL"}
    if required - default.keys():
        raise Epro2Error(f"missing source defaults for project minimums: {sorted(required - default.keys())}")
    all_safe_defaults = {layer.content[0][0] for layer in default["SAFE"].safeSpacing if layer.isOpen}
    if len(all_safe_defaults) != 1:
        raise Epro2Error("one KiCad Default clearance cannot express different per-layer SAFE [0,0] values")
    raw_track_limits = [r for r in plan.rules if r["constraint"] == "track_width"]
    if not raw_track_limits:
        raise Epro2Error("no source track floor was verified")
    radius = default["RADIUS"]
    via_floor = float(mm(radius.minRadius, 2)), "RADIUS.minRadius × 2"
    if any(rule["constraint"] == "via_diameter" and "through_via_comparison" in rule for rule in plan.rules):
        # The board setting provides the fallback and the project-wide
        # minimum used by the editor. Each selected custom rule retains its
        # own interval; later matches can enforce a stricter minimum.
        via_floor = (min(float(rule["bounds"]["min"]) for rule in plan.rules
                         if rule["constraint"] == "via_diameter" and "min" in rule["bounds"]),
                     "minimum of emitted RADIUS via_diameter bounds; through-via DRC uses source quantization")
    track = default["TRACK"].track.content
    differential = default["DIFFER_ENTAIL"]
    values = {
        "min_clearance": (0, "SAFE custom rules"),
        "min_track_width": (min(float(rule["bounds"]["min"]) for rule in raw_track_limits),
                            "minimum of active TRACK and DIFFER_ENTAIL width rules"),
        "min_via_diameter": via_floor,
        "min_through_hole_diameter": (0, "RADIUS.hole_size applies only to vias"),
        "min_via_annular_width": (0, "approved annulus alignment"),
        "min_hole_clearance": (0, "SAFE drill-to-copper constraints"),
        "min_hole_to_hole": (0, "OTHER.holeClearance or explicit SAFE hole-to-hole scope"),
        "min_copper_edge_clearance": (0, "SAFE edge_clearance constraints"),
        "min_silk_clearance": (0, "source has no numeric silk clearance minimum"),
        "min_text_height": (0, "source has no numeric text-height minimum"),
        "min_text_thickness": (0, "source has no numeric text stroke minimum"),
    }
    if any(rule["constraint"] == "zone_connection" and rule["bounds"]["style"] == "thermal_reliefs"
           for rule in plan.rules):
        values["min_resolved_spokes"] = (1, "SEMANTICS_INFERRED: source has no explicit resolved-spoke minimum")
    net_settings = {
        "clearance": (float(mm(all_safe_defaults.pop())), "SAFE [0,0]"),
        "track_width": (float(mm(_uniform_defaults(track, "stroDef"))), "TRACK.stroDef"),
        "via_diameter": (float(mm(radius.defRadius, 2)), "RADIUS.defRadius × 2"),
        "via_drill": (float(mm(radius.defInner, 2)), "RADIUS.defInner × 2"),
        "diff_pair_width": (float(mm(_uniform_defaults(differential.stroWidth.content, "stroDef"))),
                            "DIFFER_ENTAIL.stroWidth.stroDef"),
        "diff_pair_gap": (float(mm(_uniform_defaults(differential.spacing.content, "spacDef"))),
                          "DIFFER_ENTAIL.spacing.spacDef"),
    }
    board_rules = project.setdefault("board", {}).setdefault("design_settings", {}).setdefault("rules", {})
    config = project.setdefault("net_settings", {})
    classes = config.setdefault("classes", [{"name": "Default"}])
    defaults = [entry for entry in classes if entry["name"] == "Default"]
    if len(defaults) != 1:
        raise Epro2Error("KiCad project must have exactly one Default network class")
    report = []
    for scope, target, settings in (("board.design_settings.rules", board_rules, values),
                                    ("net_settings.Default", defaults[0], net_settings)):
        for field, (new, evidence) in settings.items():
            previous = target.get(field, KICAD_BOARD_DEFAULTS.get(field) if target is board_rules else None)
            report.append({"field": f"{scope}.{field}", "before": previous, "after": new,
                           "source": evidence, "before_uses_kicad_default": field not in target,
                           "after_uses_kicad_default": False})
            target[field] = new
    for field in sorted(KICAD_BOARD_DEFAULTS.keys() | board_rules.keys()):
        if field not in values:
            implicit = field not in board_rules
            existing = board_rules.get(field, KICAD_BOARD_DEFAULTS.get(field))
            reason = ("no mapped thermal zone connections" if field == "min_resolved_spokes" else
                      "KiCad 10.0.6 implicit and outside authorized replacement list" if implicit
                      else "retained from prior project settings")
            report.append({"field": "board.design_settings.rules." + field, "before": existing,
                           "after": existing, "source": reason,
                           "before_uses_kicad_default": implicit, "after_uses_kicad_default": implicit})
    return report


def _margin_settings(board, model, plan):
    setup = one(board, "setup")
    if setup is None:
        raise Epro2Error("no KiCad board setup section")
    existing_testpoints = [pad for fp in nodes(board, "footprint") for pad in nodes(fp, "pad")
                           if str(value(pad, "property")) == "pad_prop_testpoint"]
    for rule in model.rules:
        if not rule.default or rule.kind not in ("PASTE", "SOLDER"):
            continue
        ctx = rule.context
        field = "pad_to_mask_clearance" if rule.kind == "SOLDER" else "pad_to_paste_clearance"
        if ctx.padTopExpan != ctx.padBotExpan:
            plan.note(rule, "padTopExpan / padBotExpan", [ctx.padTopExpan, ctx.padBotExpan], "BLOCKED",
                      "KiCad single board margin cannot express unequal top/bottom margins, including PTH")
        else:
            target = float(mm(ctx.padTopExpan))
            if target or one(setup, field):
                set_value(setup, field, target)
            for source in ("padTopExpan", "padBotExpan"):
                plan.note(rule, source, getattr(ctx, source), "MAPPED",
                          "board default, retained per-pad overrides take precedence", target=field, target_mm=target)
        if rule.kind == "SOLDER":
            if ctx.viaTopExpan == ctx.viaBotExpan == -1000:
                set_value(setup, "tenting", [S("front"), S("yes")], [S("back"), S("yes")])
                for source in ("viaTopExpan", "viaBotExpan"):
                    plan.note(rule, source, -1000, "MAPPED", "both sides tented", target="setup.tenting")
            else:
                plan.note(rule, "viaTopExpan / viaBotExpan", [ctx.viaTopExpan, ctx.viaBotExpan], "BLOCKED",
                          "only the jointly tented sentinel has a verified mapping")
        for source in ("testPointTopExpan", "testPointBotExpan"):
            if rule.kind == "PASTE" and existing_testpoints and closed_testpoint_paste(model) and all(
                str(pad[2]) == "smd" and (one(pad, "solder_paste_margin") is not None or
                    not any(str(layer).endswith(".Paste") for layer in one(pad, "layers")[1:]))
                for pad in existing_testpoints
            ):
                plan.note(rule, source, getattr(ctx, source), "MAPPED",
                          "SMD testpoint Paste layer omitted unless the source specifies a local expansion")
                continue
            plan.note(rule, source, getattr(ctx, source), "BLOCKED" if existing_testpoints else "NOT_APPLICABLE",
                      "testpoint source identity and per-side overrides need evidence" if existing_testpoints
                      else "no positively identified source testpoint pads")


def apply_plan(plan, document, model, board, project):
    """Validate before mutation; callers must use a copied project and check DRC."""
    if plan.errors:
        raise Epro2Error("\n".join(plan.errors))
    rule_text = render_rules(plan)
    zones = nodes(board, "zone")
    for entry in plan.pours:
        zone = zones[entry["target_index"]]
        if value(zone, "uuid") != entry["target_uuid"] or one(zone, "keepout") or one(zone, "attr"):
            raise Epro2Error("stale or invalid target POUR association")
        if one(zone, "connect_pads") is None:
            raise Epro2Error("target POUR is missing its connect_pads settings")
    floors = _board_constraints(project, plan, model)
    _margin_settings(board, model, plan)
    for entry in plan.pours:
        zone = zones[entry["target_index"]]
        connection = one(zone, "connect_pads")
        actual_before = value(connection, "clearance")
        local = float(mm(entry["local_clearance_minimum_mil"]))
        set_value(zone, "name", entry["target_name"])
        set_value(connection, "clearance", local)
        entry.update(status="MAPPED", local_clearance_before_mm=actual_before, local_clearance_after_mm=local)
    physical_layers = [{"line": r.line, "id": r.identifier, "record": r.data}
                       for r in document.records if r.kind == "LAYER_PHYS"]
    layer_thickness = value(one(board, "general") or [], "thickness")
    return rule_text, floors, {"status": "existing verified board thickness retained", "board_thickness_mm": layer_thickness,
                              "stackup": "full source stackup deferred by user", "source_layers": physical_layers}


def coverage_report(plan, model, *, floors=(), stackup=None):
    per_rule = {}
    for item in plan.coverage:
        identity = (item["type"], item.get("source_rule", item["name"]))
        per_rule.setdefault(identity, []).append(item)
    inventory = []
    for rule in model.rules:
        rows = per_rule.get((rule.kind, rule.name), [])
        source = asdict(rule.context)
        record = {"type": rule.kind, "name": rule.name, "source_line": rule.line, "default": rule.default,
                  "source_fields": source, "fields": rows}
        if isinstance(rule.context, Safe):
            actual = {}
            for row in rows:
                if row.get("cell") is not None:
                    actual.setdefault(row["field"], []).append(row)
            record["matrix_cells"] = [
                {"field": field, "source_mil": mil, "cell": [i, j], "mappings": actual.get(field, []),
                 "status": ("BLOCKED" if any(r["status"] == "BLOCKED" for r in actual[field])
                            else "MAPPED_EQUIVALENT_FORM" if all(r["status"] == "MAPPED_EQUIVALENT_FORM"
                                                                 for r in actual[field])
                            else "MAPPED") if field in actual else "NOT_APPLICABLE",
                 "reason": None if field in actual else "cell not selected for this rule and object scope"}
                for layer in rule.context.safeSpacing for i, values in enumerate(layer.content)
                for j, mil in enumerate(values)
                for field in (f"safeSpacing[layerId={layer.layerId}].content[{i}][{j}]",)
            ]
        if rows:
            record["status"] = "BLOCKED" if any(r["status"] == "BLOCKED" for r in rows) else (
                "MAPPED" if any(r["status"].startswith("MAPPED") for r in rows) else "NOT_APPLICABLE")
        else:
            record.update(status="NOT_APPLICABLE", reason="no selected KiCad DRC or fabrication scope")
        inventory.append(record)
    selectors = []
    for selector in model.selectors:
        selected_pours = [p["pour_name"] for p in plan.pours if any(f"line {selector.line}" in p.get(k, "")
                          for k in ("matrix_source", "connection_source"))]
        scope = f"{selector.target_type} {selector.target}"
        assigned_rules = sum(item.get("name", "").endswith(" " + scope) for item in plan.rules)
        if selector.target_type == "DIFF_PAIR":
            assigned_rules += sum(item["type"] == "DIFFER_ENTAIL" and item["name"].endswith(" " + selector.target)
                                  for item in plan.rules)
        selectors.append({**asdict(selector), "pours": selected_pours, "generated_rule_count": assigned_rules,
                          "status": "MAPPED" if assigned_rules or selected_pours else "NOT_APPLICABLE",
                          "reason": None if assigned_rules or selected_pours else "no matching rule/zone scope"})
    return {"schema": "jlc2kicad-epro2-rule-coverage/v1", "rules_source": "epro2",
            "row_types": ROW_TYPES, "rules": inventory, "selectors": selectors, "pours": plan.pours,
            "board_constraints": list(floors), "layer_physical": stackup,
            "issues": plan.errors, "schema_diagnostics": model.diagnostics,
            **({"via_size_comparison": plan.via_size_comparison} if plan.via_size_comparison is not None else {}),
            "rendered_rules": len(plan.rules), "coverage_counts": dict(Counter(r["status"] for r in plan.coverage))}


def write_coverage(folder: Path, report):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "rule-coverage.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n",
                                              encoding="utf-8", newline="\n")
    counts = f"生成 {report['rendered_rules']} 条 KiCad 自定义规则。"
    if "graphical_editor" in report:
        gui = report["graphical_editor"]
        counts = (f"{report['rendered_rules']} 项检查约束写入 {gui['active_rules']} 条图形规则。"
                  f"另有 {gui['reference_entries']} 个资料条目。")
    lines = ["# EPRO2 规则覆盖", "", counts, "",
             "| 铺铜 | 网络 | 层 | SAFE | 连接规则 | 本地间距 mm | 选择依据 |",
             "| --- | --- | --- | --- | --- | --- | --- |"]
    if "graphical_editor" in report:
        from .epro2_gui import matrix_tables
        lines[4:4] = matrix_tables(report)
    for pour in report["pours"]:
        source = f"{pour.get('matrix_source', '')} / {pour.get('connection_source', '')}"
        cells = [pour.get(k, "") for k in ("pour_name", "net", "target_layer", "matrix", "connection",
                                          "local_clearance_after_mm")]
        lines.append("| " + " | ".join(str(v).replace("|", "\\|") for v in [*cells, source]) + " |")
    lines.extend(("", "## 约束映射", "", "| 类型 | 规则 | 字段 | 状态 | 理由 |", "| --- | --- | --- | --- | --- |"))
    for record in report["rules"]:
        items = record["fields"] or [record]
        for item in items:
            cells = [record["type"], record["name"], item.get("field", "ruleContext"), item["status"],
                     item.get("reason", item.get("constraint", ""))]
            lines.append("| " + " | ".join(str(v).replace("|", "\\|") for v in cells) + " |")
    (folder / "rule-coverage.md").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
