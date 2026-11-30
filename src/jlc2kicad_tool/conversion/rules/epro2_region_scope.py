"""Source center/control-point membership for regional drill-to-copper rules.

The 3.2.149 worker gE.isInConstraint tests track control points and pad/via
centers, not copper intersection. This deliberately supports non-overlapping,
axis-aligned rectangular regions, straight source LINEs, pads, and through
vias. Curves, competing regions and unsupported layer tables remain guarded.
"""
from decimal import Decimal
from math import floor, isfinite

from ...kicad.kicad_document import S, nodes, one, value
from ...source.epro2_design import uid
from .epro2_map import FILL_GROUP, both, mm, quoted, rowscope

LINE_SCOPE = "EPRO source straight rule tracks"
ARC_SCOPE = "EPRO source curved rule tracks"
LINEAR_FILL_SCOPE = "EPRO source linear fixed copper"
EVIDENCE = "3.2.149 worker isInConstraint/getConstraintRule/generateConstraints; rectangular source SAFE scopes"
KICAD_COPPER_DRC_EPSILON_NM = 500


def straight_via_distance_window(source_mil):
    """Tg/Cg coordinates and XI SAFE tables divide mil by 10 before DRC.

    checkIsDRCError rounds *both* internal distance and limit to two decimals.
    Its quantum is therefore 0.1 mil, not 0.01 mil. Copper DRC in stock KiCad
    subtracts 500 nm from the written limit; compensate that existing epsilon
    to reproduce the source cutoff rather than applying an arbitrary margin.
    """
    if isinstance(source_mil, bool) or not isinstance(source_mil, (int, float)) or not isfinite(source_mil):
        return None
    bucket = floor((source_mil / 10) * 100 + .5 + 1e-10)
    cutoff = bucket * 2540 - 1270
    native = cutoff + KICAD_COPPER_DRC_EPSILON_NM
    if source_mil <= 0 or cutoff <= 0 or native > (1 << 31) - 1:
        return None
    return {"step_nm": 2540, "source_bucket": bucket, "source_cutoff_nm": cutoff,
            "native_min_nm": native, "native_min_mm": str(Decimal(native).scaleb(-6)),
            "nominal_source_mil": source_mil, "internal_unit_mil": 10,
            "evidence_level": "SOURCE_SEMANTICS_VERIFIED"}


def rectangle(record):
    path = record.data.get("path", []) if record else []
    if len(path) != 1 or len(path[0]) != 7 or path[0][0] != "R":
        return False
    _, x, y, width, height, radius, angle = path[0]
    return (all(isinstance(v, (int, float)) and not isinstance(v, bool) and isfinite(v)
                for v in (x, y, width, height, radius, angle))
            and width > 0 and height > 0 and radius == angle == 0)


def _overlap(a, b):
    x, y = a["bounds_mm"], b["bounds_mm"]
    return all(x[i] <= y[i+2] and y[i] <= x[i+2] for i in (0, 1))


def _point(area, side, prefix):
    x0, y0, x1, y1 = area["bounds_mm"]
    return (f"({side}.{prefix}X >= {x0:.6f}mm && {side}.{prefix}X <= {x1:.6f}mm && "
            f"{side}.{prefix}Y >= {y0:.6f}mm && {side}.{prefix}Y <= {y1:.6f}mm)")


def membership(area, side, *, linear_fill=False, safe_arc=False):
    """Native expressions are dynamic under item movement and rule-value edits."""
    layer = "" if area["source_layer_id"] == 12 else f" && {side}.Layer == {quoted(area['layers'][0])}"
    straight = (f"({side}.Type == 'Track' && {side}.memberOfGroup({quoted(LINE_SCOPE)})"
                f"{layer} && {_point(area, side, 'Start_')} && {_point(area, side, 'End_')})")
    pad = (f"({side}.Type == 'Pad' && ({side}.Pad_Type == 'Through-hole' || "
           f"{side}.Pad_Type == 'NPTH, mechanical' || ({side}.Pad_Type == 'SMD'{layer})) "
           f"&& {_point(area, side, 'Position_')})")
    via = (f"({side}.Type == 'Via' && {side}.Via_Type == 'Through' "
           f"&& {_point(area, side, 'Position_')})")
    fill = (f" || ({side}.Type == 'Graphic' && {side}.memberOfGroup({quoted(LINEAR_FILL_SCOPE)})"
            f" && {side}.Shape == 'Polygon' && {side}.Line_Width == 0mm{layer}"
            f" && {side}.enclosedByArea({quoted(area['name'])}))") if linear_fill else ""
    arc = (f" || ({side}.Type == 'Track' && {side}.memberOfGroup({quoted(ARC_SCOPE)}){layer}"
           f" && {side}.enclosedByArea({quoted(area['name'])}))") if safe_arc else ""
    return f"({straight} || {pad} || {via}{fill}{arc})"


def _linear_fill_scope(document, board):
    """Nest a verified subset under FILL_GROUP, preserving existing row 6 rules."""
    from ..pcb.epro2_geometry import paths, primitives, single_polygon
    groups = nodes(board, 'group')
    parents = [g for g in groups if g[1] == FILL_GROUP]
    if len(parents) != 1 or any(g[1] == LINEAR_FILL_SCOPE for g in groups):
        return []
    parent = parents[0]; old = one(parent, 'members')
    if old is None:
        return []
    target = {str(value(n, 'uuid')): n for n in nodes(board, 'gr_poly')}
    members = []
    for row in document.records:
        d = row.data
        if (row.kind != 'FILL' or d.get('fillStyle') != 'SOLID' or d.get('isBridgingCopper')
                or not d.get('netName')):
            continue
        key = uid(document.uuid, 'FILL', row.identifier)
        node = target.get(key)
        if (node is None or key not in old or not str(value(node, 'layer', '')).endswith('.Cu')
                or value(one(node, 'stroke'), 'width') != 0 or str(value(node, 'fill')) != 'yes'
                or any(key in (one(g, 'members') or []) for g in groups if g is not parent)):
            continue
        try:
            path, = paths(d['path'])
            if not all(p[0] == 'line' for p in primitives(path, close=True)):
                continue
            single_polygon(d['path'])
        except (ValueError, KeyError, TypeError, IndexError):
            continue
        members.append(key)
    if members:
        key = uid(document.uuid, 'RULE_SCOPE', LINEAR_FILL_SCOPE)
        old[:] = [old[0], *[v for v in old[1:] if v not in members], key]
        board.append([S('group'), LINEAR_FILL_SCOPE, [S('uuid'), key], [S('members'), *sorted(members)]])
    return members


def _drill(side):
    return (f"(({side}.Type == 'Via' && {side}.Via_Type == 'Through') || "
            f"({side}.Type == 'Pad' && ({side}.Pad_Type == 'Through-hole' || "
            f"{side}.Pad_Type == 'NPTH, mechanical')))")


def _partner(index, side, *, safe_arc=False):
    term = rowscope(index, side)
    if index == 0:
        source = f"{side}.memberOfGroup({quoted(LINE_SCOPE)})"
        if safe_arc:
            source = f"({source} || {side}.memberOfGroup({quoted(ARC_SCOPE)}))"
        term += f" && {source}"
    if index == 5:
        term += f" && {side}.Via_Type == 'Through'"
    if index == 6:
        term = (f"{side}.Type == 'Graphic' && {side}.memberOfGroup({quoted(LINEAR_FILL_SCOPE)})"
                f" && {side}.Shape == 'Polygon' && {side}.Line_Width == 0mm")
    return f"({term})"


def apply_hole_regions(active, document, model, board, areas, unresolved, block):
    """Add source-scoped rules without changing board floors or legacy rules."""
    safe_areas = [a for a in areas if "SAFE" in a["types"]]
    if not safe_areas:
        return None
    default = next((r for r in model.rules if r.kind == "SAFE" and r.default), None)
    if (unresolved or not default or default.context.isForAll != "ALL"
            or any("SAFE" in s.ruleKeyValue and s.target_type not in ("POUR", "REGION") for s in model.selectors)):
        block("SAFE", "regional hole clearance needs resolved regions and board-wide ordinary SAFE selection")
        return None
    records = {r.identifier: r for r in document.records if r.kind == "REGION"}
    by_name = {r.name: r for r in model.rules if r.kind == "SAFE"}
    eligible, rejected = [], []
    for area in safe_areas:
        ref = area["source_rule_refs"]["SAFE"]
        rule = default if ref in (None, "", "default") else by_name.get(ref)
        reason = None
        if not rectangle(records.get(area["source_id"])):
            reason = "regional hole membership requires an unrounded axis-aligned rectangle"
        elif any(other is not area and _overlap(area, other) for other in areas):
            reason = "overlapping source region priority is outside the supported hole scope"
        elif not rule or rule.context.isForAll != "ALL" or not rule.context.safeSpacing[0].isOpen:
            reason = "regional hole SAFE reference or layer table is unresolved"
        if reason:
            rejected.append(area)
            block("SAFE", reason, source_id=area["source_id"], selector_line=area["selector_line"])
        else:
            eligible.append((area, rule, rule.context.safeSpacing[0]))
    if not eligible:
        return None
    if any(len(g) > 1 and g[1] == LINE_SCOPE for g in nodes(board, "group")):
        block("SAFE", "source straight-track scope group name is already present")
        return None
    identities = {uid(document.uuid, "LINE", r.identifier) for r in document.records
                  if r.kind == "LINE" and isinstance(r.identifier, str)}
    members = sorted(str(value(s, "uuid")) for s in nodes(board, "segment")
                     if value(s, "width", 0) > 0 and str(value(s, "uuid")) in identities)
    arc_ids = {uid(document.uuid, "ARC", r.identifier) for r in document.records if r.kind == "ARC"}
    arc_members = sorted(str(value(n, "uuid")) for n in nodes(board, "arc")
                         if value(n, "width", 0) > 0 and str(value(n, "uuid")) in arc_ids)
    if any(g[1] == ARC_SCOPE or set(arc_members).intersection((one(g, "members") or [])[1:])
           for g in nodes(board, "group")):
        block("SAFE", "source arc identities conflict with an existing editor group")
        arc_members = []
    fill_members = _linear_fill_scope(document, board)
    inside = lambda area, side: membership(area, side, linear_fill=bool(fill_members), safe_arc=bool(arc_members))
    # Membership records source object type only; numeric positions remain live
    # properties in each rule. Newly created/unclassified tracks use legacy rules.
    known = " || ".join(inside(area, side) for area, _, _ in eligible for side in ("A", "B"))
    unknown = " && ".join(
        f"!{inside(area, side)}" if rectangle(records.get(area["source_id"]))
        else f"!{side}.intersectsArea({quoted(area['name'])})"
        for area in rejected for side in ("A", "B")) or "1"
    # Full copper containment implies all source arc control points are inside;
    # disjoint copper implies all are outside. Partial overlaps are deliberately
    # excluded because KiCad does not expose the source arc midpoint property.
    if arc_members:
        for side in ("A", "B"):
            decisions = []
            for area in safe_areas:
                layer_guard = "" if area["source_layer_id"] == 12 else f"{side}.Layer != {quoted(area['layers'][0])} || "
                decisions.append(f"({layer_guard}{side}.enclosedByArea({quoted(area['name'])}) || "
                                 f"!{side}.intersectsArea({quoted(area['name'])}))")
            unknown += f" && (!{side}.memberOfGroup({quoted(ARC_SCOPE)}) || ({' && '.join(decisions)}))"
    bases = [r for r in active.rules if r["constraint"] == "hole_clearance"
             and r.get("source_scope") is None and r.get("cell", [None])[0] == 12
             and r["cell"][1] in range(7 if fill_members else 6) and r["source_rule"] == default.name and r["layer"] is None]
    written = []
    for base in bases:
        opposite = base["cell"][1]
        candidates = []
        for area, rule, row in eligible:
            if row.content[12][opposite] <= 0:
                block("SAFE", "nonpositive regional hole limits have unverified disabled-check semantics",
                      source_id=area["source_id"], cell=[12, opposite])
                continue
            if opposite in (2, 4, 5) and len({row.content[12][k] for k in (2, 4, 5)}) != 1:
                block("SAFE", "directional drill/copper roles have different source limits",
                      source_id=area["source_id"], cell=[12, opposite])
                continue
            candidates.append((area, rule, row))
        if len(candidates) != len(eligible):
            continue  # no incomplete maximum-of-two-regions reconstruction
        objects = both(_drill, lambda side: _partner(opposite, side, safe_arc=bool(arc_members)))
        guard = f"({objects}) && ({unknown})"
        choices = [(None, default, default.context.safeSpacing[0], f"!({known})")]
        # Source takes the greatest regional cell selected by either object.
        # KiCad takes the last matching rule; ascending limits preserve that.
        choices += [(area, rule, row, f"({inside(area, 'A')} || {inside(area, 'B')})")
                    for area, rule, row in sorted(candidates, key=lambda a: (a[2].content[12][opposite], a[0]["name"]))]
        for area, rule, row, condition in choices:
            source_mil = row.content[12][opposite]
            item = active.emit(rule, f"safeSpacing[layerId={row.layerId}].content[12][{opposite}]", source_mil,
                               f"source membership [12,{opposite}]", "hole_clearance", {"min": mm(source_mil)},
                               f"{guard} && ({condition})", evidence=EVIDENCE,
                               scope=area["name"] if area else "source default")
            item.update(cell=[12, opposite], source_mil=source_mil, target_mm=str(mm(source_mil)),
                        source_scope=area["name"] if area else "source default",
                        source_types=base["source_types"], source_region_membership={
                            "source_id": area["source_id"] if area else None,
                            "semantics": "track control points / pad and through-via centers / verified linear-fill polygon containment",
                            "evidence_level": "SOURCE_SEMANTICS_VERIFIED", "straight_track_group": LINE_SCOPE})
            written.append(item["name"])
    # Restrict distance quantization to real source straight lines against
    # NORMAL through vias. It does not change pour refill or pad-hole checks.
    rounded = [r for r in active.rules if r.get("source_region_membership") and r["cell"] == [12, 0]]
    through_pair = both(lambda side: f"({side}.Type == 'Via' && {side}.Via_Type == 'Through')",
                        lambda side: _partner(0, side))
    for original in rounded:
        window = straight_via_distance_window(original["source_mil"])
        if window is None:
            block("SAFE", "source rounded hole comparison is outside the supported positive range",
                  rule=original["source_rule"], cell=original["cell"])
            continue
        rule = by_name[original["source_rule"]]
        item = active.emit(rule, original["field"], original["source_value"], "rounded straight-track to through-via hole",
                           "hole_clearance", {"min": window["native_min_mm"]},
                           f"({original['condition']}) && ({through_pair})", scope=original["source_scope"],
                           evidence="3.2.149 Tg.feed/Cg.feed/XI.addTable/checkIsDRCError; stock KiCad copper sub_e")
        for field in ("cell", "source_mil", "target_mm", "source_types", "source_region_membership", "source_scope"):
            item[field] = original[field]
        item["source_distance_comparison"] = window
        written.append(item["name"])
    if written:
        board.append([S("group"), LINE_SCOPE, [S("uuid"), uid(document.uuid, "RULE_SCOPE", LINE_SCOPE)],
                      [S("members"), *members]])
        if arc_members:
            board.append([S("group"), ARC_SCOPE, [S("uuid"), uid(document.uuid, "RULE_SCOPE", ARC_SCOPE)],
                          [S("members"), *arc_members]])
    return {"written_rules": written, "straight_track_count": len(members), "linear_fill_count": len(fill_members),
            "arc_track_count": len(arc_members),
            "supported_regions": [a["source_id"] for a, _, _ in eligible],
            "unsupported_regions": [a["source_id"] for a in rejected],
            "unsupported_objects": "arcs partially intersecting region boundaries, blind/buried/microvias, unclassified tracks, curved or unclassified fills, teardrops/text/pours",
            "edit_scope": "values and item coordinates are live; changing source object type or adding tracks requires reconversion"}
