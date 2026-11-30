"""Apply independently resolved rule scopes to otherwise incomplete V3 projects."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import replace
from itertools import combinations

from ..pcb.epro2_board import _zone
from ..pcb.epro2_geometry import pcb_xy, mil, paths, primitives
from ...kicad.kicad_document import nodes, one, set_value, value
from ...source.epro2 import Epro2Error
from ...source.epro2_design import uid
from .epro2_emit import KICAD_BOARD_DEFAULTS, _margin_settings, render_rules
from .epro2_map import (PlannedRules, _connections, _differential, _matrix, _scalar_rules,
                        both, layer_map, mm, net_scope, quoted)
from .epro2_region_scope import apply_hole_regions
from .epro2_pour_regions import apply_pour_pad_regions
from .epro2_pad_connections import apply_region_pad_connections
from .epro2_outline_clearance import (OUTLINE_CELLS, linear_source_outline, map_outline_pair, outline_nominal_minimum,
                                      outline_drill_is_subsumed, outline_group,
                                      unresolved_zone_region, unverified_drilled_pad_classes)

# The verified reader uses layer 1 as the fallback for TRACK, DIFFER_ENTAIL
# and COPPER tables. Source engine proof is recorded in the validation report.
SCOPED_EDITOR = "3.2.149.88089769"
REFERENCE_LAYER = 1


def _guard(item, condition):
    if condition:
        from .matrix_ir import guard
        guard(item, condition)


def _rule_table(table, layer):
    if table.isOpen is not True:
        return None
    records = {row.layerId: row for row in table.content}
    return records.get(layer, records.get(REFERENCE_LAYER))


def _table_plan(table, layers):
    source = {layer: _rule_table(table, layer) for layer in layers}
    if not any(source.values()):
        raise Epro2Error("rule table has no enabled applicable layer")
    if len(set(source.values())) == 1:
        row, = set(source.values())
        return replace(table, content=(row,)), {row.layerId: None}, {row.layerId: row.layerId}
    return replace(table, content=tuple(replace(row, layerId=layer) for layer, row in source.items() if row)), layers, {
        layer: row.layerId for layer, row in source.items() if row}


def _scope_region(entry, layer):
    return layer is None or layer in entry["layers"]


def _outside(regions, layer, sides=("A", "B"), non_zone=False):
    return " && ".join((f"({side}.Type == 'Zone' || !{side}.intersectsArea({quoted(a['name'])}))" if non_zone
                        else f"!{side}.intersectsArea({quoted(a['name'])})")
                       for a in regions if _scope_region(a, layer) for side in sides)


def _bounds(zone):
    vertices = one(one(zone, "polygon"), "pts")[1:]
    xy = [p[1:3] for p in vertices]
    return [min(p[axis] for p in xy) for axis in (0, 1)] + [max(p[axis] for p in xy) for axis in (0, 1)]


def _near_zone(area, zone, layer, distance):
    if not _scope_region(area, layer):
        return False
    a, b = area["bounds_mm"], _bounds(zone)
    return all(a[i] - distance <= b[i+2] and b[i] - distance <= a[i+2] for i in (0, 1))


def _areas(document, model, board, layers, offset):
    """Return exact passive rule areas and the selectors without safe bounds."""
    geometry = {r.identifier: r for r in document.records if r.kind == "REGION"}
    refs = {s.target: s for s in model.selectors if s.target_type == "REGION"}
    taken = Counter(value(z, "name").casefold() for z in nodes(board, "zone"))
    for key in refs:
        row = geometry.get(key)
        name = row.data.get("name") if row else None
        if isinstance(name, str) and name:
            taken[name.casefold()] += 1
    areas, unresolved = [], []
    for key, selector in refs.items():
        row = geometry.get(key)
        try:
            if not row or row.data.get("regionType") != "CONSTRAINT" or row.data.get("prohibitType"):
                raise Epro2Error("selector has no uniquely identified passive source constraint polygon")
            number = row.data["layerId"]
            copper = list(layers.values()) if number == 12 else [layers[number]]
            name = row.data.get("name")
            if not isinstance(name, str) or not name.strip():
                raise Epro2Error("source constraint has no name")
            quoted(name)
            if taken[name.casefold()] != 1:
                raise Epro2Error("source constraint name is ambiguous under KiCad case-insensitive matching")
            node = _zone(row, lambda pt: pcb_xy(pt, offset), copper, "", uid(document.uuid, "REGION", key),
                         keepout=set())
            set_value(node, "name", name)
            areas.append({"name": name, "source_id": key, "source_line": row.line, "selector_line": selector.line,
                          "source_layer_id": number, "types": sorted(selector.ruleKeyValue),
                          "source_rule_refs": dict(selector.ruleKeyValue), "source_copper_refs": dict(selector.copperValue),
                          "source_inner_plane_refs": dict(selector.innerPlaneValue),
                          "layers": copper, "bounds_mm": _bounds(node),
                          "membership": "native whole-copper containment with competing scopes excluded",
                          "node": node})
            source_paths = paths(row.data['path'])
            if len(source_paths) == 1:
                shapes = list(primitives(source_paths[0], close=True))
                if len(shapes) == 1 and shapes[0][0] == 'circle':
                    areas[-1]['source_circle_mm'] = [*pcb_xy(shapes[0][1], offset), mil(shapes[0][3])]
        except (KeyError, TypeError, ValueError, IndexError) as error:
            unresolved.append({"source_id": key, "line": selector.line, "types": sorted(selector.ruleKeyValue),
                               "reason": str(error)})
    return areas, unresolved


def _write_floor(project, field, after, source):
    settings = project["board"]["design_settings"]["rules"]
    before = settings.get(field, KICAD_BOARD_DEFAULTS.get(field))
    settings[field] = float(after)
    return {"field": f"board.design_settings.rules.{field}", "before": before, "after": float(after),
            "source": source, "before_uses_kicad_default": True, "after_uses_kicad_default": False}


def apply_scoped_rules(original, document, model, board, project, offset, editor_version, renames, *,
                       outline_members=(), pour_trace=None):
    """Return an active plan, independent source changes, and a scope ledger.

    This fallback is for incomplete, schema-valid standalone V3 PCBs. Where
    selection is unknown, keep the native fallback and retain source evidence.
    A scoped plan never clears a limit to accommodate a proposed custom rule.
    """
    selector_order = {"NET_CLASS": 4, "NET": 4, "DIFF_PAIR": 4, "EQ_LEN_GRP": 4, "POUR": 2, "REGION": 2}
    if (model.blocked or editor_version != SCOPED_EDITOR
            or any(s.ruleOrder != selector_order.get(s.target_type) for s in model.selectors)):
        return None
    layers = layer_map(document, board)
    declarations = {(r.kind, r.name): r for r in model.rules}
    defaults = {r.kind: r for r in model.rules if r.default}
    selectors = {(s.target_type, s.target): s for s in model.selectors}
    by_net = {n.name: n for n in model.nets}
    active = PlannedRules(matrix_basis=original.matrix_basis, via_size_comparison=original.via_size_comparison)
    active.pours = [dict(p) for p in original.pours]
    areas, unresolved = _areas(document, model, board, layers, offset)
    restrictions = list(unresolved)

    def block(kind, reason, **fields):
        restrictions.append({"type": kind, "reason": reason, **fields})

    def get(kind, name):
        return defaults.get(kind) if name in (None, "", "default") else declarations.get((kind, name))

    def net_selector(name, kind, field="ruleKeyValue"):
        net = by_net.get(name)
        order = (selectors.get(("NET", name)), selectors.get(("NET_CLASS", net.netType)) if net else None)
        for selector in order:
            if selector and kind in getattr(selector, field):
                return (getattr(selector, field)[kind], f"{selector.target_type}.{field}.{kind} at line {selector.line}",
                        (selector.line, f"{field}.{kind}"))
        return None, "default", None

    def has_scoped(kind, except_types=()):
        return any(kind in s.ruleKeyValue and s.target_type not in except_types for s in model.selectors)

    # The source RADIUS comparison scopes through vias. KiCad's generic
    # through-hole board floor also targets pads, so leave that floor alone.
    floor_updates = []
    radius = defaults.get("RADIUS")
    if radius and not has_scoped("RADIUS") and original.via_size_comparison and original.via_size_comparison["enabled"]:
        comparison = original.via_size_comparison
        if comparison.get("unrepresentable_dimensions"):
            block("RADIUS", "source bucket boundary cannot be preserved for every via",
                  source_vias=comparison["unrepresentable_dimensions"])
        else:
            _scalar_rules(active, radius, layers)
            bounds = [float(r["bounds"]["min"]) for r in active.rules if r["constraint"] == "via_diameter"]
            floor_updates.append(("min_via_diameter", min(bounds),
                                  f"board-wide RADIUS line {radius.line}, with the verified diameter comparison"))
            if comparison["evidence_level"] == "SOURCE_SEMANTICS_VERIFIED":
                # The normal-via size check compares the outer and drilled diameters
                # independently. Unsupported via types keep the board floor.
                active.emit(radius, "ruleContext", None, "normal through via annulus", "annular_width",
                            {"min": 0}, "A.Type == 'Via' && A.Via_Type == 'Through'",
                            evidence="Source checkVia tests outer and drill limits independently; "
                                     "no positive annular floor in this ordinary RADIUS check.")
                item = active.emit(radius, "ruleContext", None, "PTH pad annulus source floor", "annular_width",
                                   {"min": 0}, "A.Type == 'Pad' && A.Pad_Type == 'Through-hole'",
                                   evidence="3.2.149 AL.checkSpecs dispatches RADIUS only to vias; "
                                            "XW.holeSize and parsed source rules have no positive PTH annular floor.")
                item["source_pth_annulus"] = {"minimum_declared": False,
                                               "evidence_level": "SOURCE_SEMANTICS_VERIFIED"}
    else:
        block("RADIUS", "a higher priority selector, unknown via comparison or missing default can affect diameter limits")

    other = defaults.get("OTHER")
    if other and not has_scoped("OTHER"):
        _scalar_rules(active, other, layers)
    elif other:
        block("OTHER", "higher-priority hole-to-hole scope is unresolved", source_line=other.line)

    # NET.netType is the source membership of a NET_CLASS. Explicit NET
    # assignments supersede its width choice. Pair rules are emitted later.
    fallback = defaults.get("TRACK")
    tracks_ok = fallback is not None and not has_scoped("TRACK", ("NET_CLASS", "NET"))
    track_start = len(active.rules)
    if tracks_ok:
        track_groups = defaultdict(list)
        for name in sorted(by_net):
            selection, _, _ = net_selector(name, "TRACK")
            if selection not in (None, "", "default"):
                track_groups[selection].append(renames.get(name, name))
        choices = []
        excluded = []
        for name, nets in sorted(track_groups.items()):
            rule = get("TRACK", name)
            try:
                if not rule:
                    raise Epro2Error("unresolved NET/NET_CLASS width rule")
                prepared = _table_plan(rule.context.track, layers)
                choices.append((rule, prepared, net_scope(nets, "A"), f"assigned {name}"))
            except Epro2Error as error:
                block("TRACK", str(error), target=name, nets=nets)
                excluded.extend(nets)
                tracks_ok = False
        try:
            prepared = _table_plan(fallback.context.track, layers)
            choices.insert(0, (fallback, prepared, "!" + net_scope(sorted(excluded), "A") if excluded else None, None))
        except Epro2Error as error:
            block("TRACK", str(error), source_line=fallback.line)
            tracks_ok = False
        for rule, (table, table_layers, origins), qualifier, scope in choices:
            start = len(active.rules)
            _scalar_rules(active, replace(rule, context=replace(rule.context, track=table)),
                          table_layers, qualifier, scope)
            for item in active.rules[start:]:
                field_id = next(i for i, name in table_layers.items() if name == item["layer"])
                item["field"] = f"track.content[layerId={origins[field_id]}]"
    else:
        block("TRACK", "unresolved higher-priority width scope or missing default TRACK")

    by_pair = defaultdict(list)
    for n in model.nets:
        if n.differentialName:
            by_pair[n.differentialName].append(n)
    differential_selection = []
    pending_pairs = []
    for name, pair in sorted(by_pair.items()):
        members = sorted(renames.get(n.name, n.name) for n in pair)
        assigned = selectors.get(("DIFF_PAIR", name))
        rule = get("DIFFER_ENTAIL", assigned.ruleKeyValue.get("DIFFER_ENTAIL") if assigned else None)
        net_rules = {get("DIFFER_ENTAIL", ref) for n in pair if (ref := net_selector(n.name, "DIFFER_ENTAIL")[0])
                     is not None}
        if (not rule or len(members) != 2 or len(set(members)) != 2 or {n.isPositiveNet for n in pair} != {True, False}
                or net_rules - {rule} or has_scoped("DIFFER_ENTAIL", ("DIFF_PAIR", "NET", "NET_CLASS"))):
            block("DIFFER_ENTAIL", "pair membership or priority of pair and NET/NET_CLASS rules is unresolved",
                  pair=name, nets=members)
            pending_pairs.extend(members)
            continue
        try:
            width, width_layers, width_origin = _table_plan(rule.context.stroWidth, layers)
            gap, gap_layers, gap_origin = _table_plan(rule.context.spacing, layers)
            if width_layers != gap_layers:
                raise Epro2Error("width and gap tables have different unresolved layer coverage")
        except Epro2Error as error:
            block("DIFFER_ENTAIL", str(error), pair=name, nets=members)
            pending_pairs.extend(members)
            continue
        differential_selection.append((rule, replace(rule.context, stroWidth=width, spacing=gap), width_layers,
                                       width_origin, gap_origin, name, members, assigned))
    if pending_pairs:
        for item in active.rules[track_start:]:
            if item["constraint"] == "track_width":
                _guard(item, "!" + net_scope(sorted(set(pending_pairs)), "A"))

    safe = defaults.get("SAFE")
    safe_regions = [r for r in areas if "SAFE" in r["types"]]
    unknown_region_safe = any("SAFE" in r["types"] for r in unresolved)
    unknown_regular_safe = has_scoped("SAFE", ("POUR", "REGION"))
    # The source chooses one region before reading that region's rule family.
    # Even a region without SAFE can prevent a second region's SAFE override.
    outline_regions = areas
    if unresolved:
        edge_group, outline_reason = None, "source outline rule region geometry is unresolved"
    else:
        edge_group, outline_reason = outline_group(board, document, outline_members, outline_regions)
    unverified_pad_classes = unverified_drilled_pad_classes(board) if edge_group else set()
    regional_edge_rows = []
    linear_region_ids = set()
    if edge_group:
        source_regions = {r.identifier: r for r in document.records if r.kind == "REGION"}
        for area in outline_regions:
            selector = selectors["REGION", area["source_id"]]
            selected = get("SAFE", selector.ruleKeyValue.get("SAFE"))
            row = None
            if selected and selected.context.isForAll == "ALL":
                candidate, = selected.context.safeSpacing
                if candidate.isOpen:
                    row = candidate
            regional_edge_rows.append((area, selected, row))
            if linear_source_outline(source_regions.get(area["source_id"])):
                linear_region_ids.add(area["source_id"])
    default_by_layer = {}
    if safe:
        if safe.context.isForAll == "ALL":
            row, = safe.context.safeSpacing
            default_by_layer = {layer: row for layer in layers}
        else:
            default_by_layer = {r.layerId: r for r in safe.context.safeSpacing if r.layerId in layers}

    def same_edge_check(left, right, opposite):
        return (right is not None and outline_drill_is_subsumed(right, opposite)
                and outline_nominal_minimum(left.content[11][opposite])
                == outline_nominal_minimum(right.content[11][opposite]))

    def regional_outline_items(item, record, opposite):
        guarded = [area for area, _, row in regional_edge_rows
                   if not same_edge_check(record, row, opposite)]
        map_outline_pair(item, opposite, None, lambda side: _outside(guarded, None, (side,)))
        item["main_outline"]["equivalent_source_regions"] = [
            area["source_id"] for area, _, row in regional_edge_rows if same_edge_check(record, row, opposite)]
        result = [item]
        # Whole-copper containment is sufficient for center-based pads/vias
        # and control-point-based tracks and copper strokes. Partial overlap
        # still uses the board fallback. An unknown winner remains blocked.
        if opposite not in (0, 1, 2, 3, 4, 5, 9):
            return result
        for area, selected, row in regional_edge_rows:
            if area not in guarded:
                continue
            if (row is None or area["source_id"] not in linear_region_ids
                    or not outline_drill_is_subsumed(row, opposite)
                    or outline_nominal_minimum(row.content[11][opposite]) is None):
                block("SAFE", "unverified native scope for different outline-to-object region clearance",
                      rule=selected.name if selected else None, source_line=selected.line if selected else None,
                      cell=[11, opposite],
                      source_id=area["source_id"], selector_line=area["selector_line"])
                continue
            source_mil = row.content[11][opposite]
            competing = [other for other, _, alternative in regional_edge_rows
                         if other is not area and not same_edge_check(row, alternative, opposite)]
            local = dict(item, name=f"{item['name']} region {area['source_id']}",
                         source_rule=selected.name, source_line=selected.line, source_mil=source_mil,
                         source_value=source_mil, target_mm=str(mm(source_mil)), source_scope=area["source_id"],
                         field=f"safeSpacing[layerId={row.layerId}].content[11][{opposite}]")

            def local_guard(side):
                inside = f"{side}.enclosedByArea({quoted(area['name'])})"
                outside = _outside(competing, None, (side,))
                return f"{inside} && {outside}" if outside else inside

            map_outline_pair(local, opposite, None, local_guard)
            local["main_outline"]["source_region_selector_line"] = area["selector_line"]
            local["main_outline"].update(source_area=area["name"], area_guard=local_guard("A"))
            active.coverage.append(local)
            result.append(local)
        return result

    def matrix(rule, record, layer, zone=None, *, custom=False, regular=None, zone_region_pending=False):
        start = len(active.rules)
        names = (zone,) if zone else ()
        _matrix(active, rule, record, layer, relation="pour" if zone else "objects",
                pours=names, all_pours=names, scope=zone)
        kept = []
        for item in active.rules[start:]:
            i, j = item["cell"]
            if item["constraint"] == "edge_clearance":
                if (i, j) not in OUTLINE_CELLS | {(11, 9), (11, 10)}:
                    reason = "unverified source object pairing with board outline"
                elif not edge_group:
                    reason = outline_reason
                elif outline_nominal_minimum(item["source_mil"]) is None:
                    reason = "source edge distance is outside the supported positive range"
                elif not zone and layer is not None:
                    reason = "unverified per-layer edge clearance for multilayer copper objects"
                elif not outline_drill_is_subsumed(record, j):
                    reason = "source drill-to-outline limit cannot be proven by copper clearance"
                elif j in unverified_pad_classes:
                    reason = "source plated pad class contains geometry with unverified hole enclosure"
                elif j == 10 and any(not same_edge_check(record, row, j) for _, _, row in regional_edge_rows):
                    reason = "source text anchor differences cannot be verified by native area geometry"
                elif zone and zone_name_counts[zone.casefold()] != 1:
                    reason = "source pour name is not unique under KiCad case-insensitive matching"
                elif zone and (
                        (not custom and regular["pour"][i][j] < regular["ordinary"][i][j])
                        or zone_region_pending):
                    reason = "source zone edge DRC and refill may select different or unresolved SAFE scopes"
                else:
                    if zone:
                        map_outline_pair(item, j, zone, lambda side: "")
                        kept.append(item)
                    else:
                        kept.extend(regional_outline_items(item, record, j))
                    continue
            elif item["constraint"] == "hole_to_hole":
                reason = "source worker chooses OTHER for two drilled objects"
            elif (i, j) == (7, 7):
                reason = "priority and equality of two selected pour matrices are not asserted in this scoped path"
            else:
                reason = None
            if reason:
                item.update(status="BLOCKED", reason=reason)
                block("SAFE", reason, rule=rule.name, source_line=rule.line, cell=item["cell"], zone=zone, layer=layer)
                continue
            if not custom:
                _guard(item, _outside(safe_regions, layer, non_zone=bool(zone)))
            if not zone and (i, j) == (0, 0) and pending_pairs:
                _guard(item, "!(AB.isCoupledDiffPair() && " + net_scope(sorted(set(pending_pairs)), "A") + ")")
            if regular is not None:
                item["clearance_resolution"] = {"source_pour_mil": regular["pour"][i][j],
                                                "source_obstacle_default_mil": regular["ordinary"][i][j],
                                                "obstacle_rule_line": safe.line,
                                                "obstacle_layer_id": regular["ordinary_layer"]}
            kept.append(item)
        active.rules[start:] = kept

    if safe and not (unknown_region_safe or unknown_regular_safe):
        if safe.context.isForAll == "ALL":
            row, = safe.context.safeSpacing
            if row.isOpen:
                matrix(safe, row, None)
        else:
            for layer, row in default_by_layer.items():
                if row.isOpen:
                    matrix(safe, row, layers[layer])
    else:
        block("SAFE", "ordinary clearance cannot bypass an unresolved non-pour selector or regional scope")

    regional_holes = apply_hole_regions(active, document, model, board, areas, unresolved, block)

    # Pair-vs-pair differences are still evaluated where both members select
    # a proven rule. Leave clearance inside unresolved SAFE regions alone.
    for rule, context, table_layers, width_origin, gap_origin, pair, members, assigned in differential_selection:
        start = len(active.rules)
        _differential(active, replace(rule, context=context), table_layers, members, pair)
        kept = []
        for item in active.rules[start:]:
            item["diff_pair_selector_line"] = assigned.line if assigned else None
            origins = width_origin if item["constraint"] == "track_width" else gap_origin
            if "[layerId=" in item["field"]:
                layer_id = next(i for i, name in table_layers.items() if name == item["layer"])
                item["field"] = item["field"].replace(f"[layerId={layer_id}]", f"[layerId={origins[layer_id]}]")
            if item["constraint"] in ("clearance", "diff_pair_gap"):
                if unknown_region_safe or unknown_regular_safe:
                    item.update(status="BLOCKED", reason="unresolved higher-priority clearance scope")
                    block("DIFFER_ENTAIL", item["reason"], pair=pair, constraint=item["constraint"])
                    continue
                _guard(item, _outside(safe_regions, item["layer"]))
            kept.append(item)
        active.rules[start:] = kept
    width_mins = [float(r["bounds"]["min"]) for r in active.rules if r["constraint"] == "track_width"]
    if (tracks_ok and width_mins and not pending_pairs and defaults["TRACK"].context.track.isOpen is True
            and all(_rule_table(defaults["TRACK"].context.track, i) for i in layers)):
        floor_updates.append(("min_track_width", min(width_mins),
                              "global minimum of covered TRACK and differential bounds across all enabled copper layers"))

    zones = nodes(board, "zone")
    zone_name_counts = Counter(value(zone, "name").casefold() for zone in zones)
    source_pours = {r.identifier: r for r in document.records if r.kind == "POUR"}
    scheduled = []
    for entry in active.pours:
        if entry["status"] != "RESOLVED" or "target_index" not in entry:
            block("POUR", entry.get("reason", "no source-to-target copper zone"), source_id=entry["source_id"],
                  source_line=entry["line"], zone=entry.get("pour_name"))
            continue
        zone = zones[entry["target_index"]]
        if value(zone, "uuid") != entry["target_uuid"] or one(zone, "keepout") or one(zone, "attr"):
            raise Epro2Error("stale or invalid scoped target POUR association")
        name, net, label, layer = entry["target_name"], entry["net"], entry["target_layer"], entry["layer_id"]
        selector = selectors.get(("POUR", entry["source_id"]))
        custom_safe = selector is not None and "SAFE" in selector.ruleKeyValue
        kind = next(r.kind for r in model.rules if r.line == entry["connection_line"])
        custom_connection = selector is not None and kind in selector.ruleKeyValue
        safe_ref, safe_source, safe_binding = net_selector(net, "PLANE" if kind == "PLANE" else "COPPER",
                                                           "innerPlaneValue" if kind == "PLANE" else "copperValue")
        base = get("SAFE", selector.ruleKeyValue["SAFE"] if custom_safe else safe_ref)
        connection_ref, connection_source, connection_binding = net_selector(net, kind)
        conn = get(kind, selector.ruleKeyValue[kind] if custom_connection else connection_ref)
        entry["safe_scope_proof"] = "custom POUR precedes region and network" if custom_safe else safe_source
        entry["connection_source"] = f"POUR.ruleKeyValue.{kind} at line {selector.line}" if custom_connection else connection_source
        if pour_trace is not None:
            pour_trace[entry["source_id"]] = {
                "matrix": (selector.line, "ruleKeyValue.SAFE") if custom_safe else safe_binding,
                "connection": (selector.line, f"ruleKeyValue.{kind}") if custom_connection else connection_binding,
            }
        local = 0
        region_connection = bool(unresolved) and not custom_connection
        if base and (custom_safe or not (unknown_regular_safe or unknown_region_safe)):
            source_rows = [r for r in base.context.safeSpacing
                           if r.isOpen and (base.context.isForAll == "ALL" or r.layerId == layer)]
            own = source_rows[0] if len(source_rows) == 1 else None
            ordinary = default_by_layer.get(layer)
            if own and (custom_safe or ordinary and ordinary.isOpen):
                effective = own if custom_safe else replace(own, content=tuple(
                    tuple(max(v, ordinary.content[i][j]) if 7 in (i, j) else v for j, v in enumerate(row))
                    for i, row in enumerate(own.content)))
                zone_region_pending = edge_group is not None and unresolved_zone_region(
                    source_pours.get(entry["source_id"]), _bounds(zone),
                    [a for a in outline_regions if _scope_region(a, label)])
                matrix(base, effective, label, name, custom=custom_safe, zone_region_pending=zone_region_pending, regular=(
                    None if custom_safe else {"pour": own.content, "ordinary": ordinary.content,
                                              "ordinary_layer": ordinary.layerId}))
                # For a zone-wide fallback all pairs must have the same lower
                # bound, including where another zone or a region takes over.
                threshold = float(mm(min(*effective.content[7], *(row[7] for row in effective.content[8:]))))
                other_zones = [p for p in active.pours if p.get("target_layer") == label and p.get("target_name") != name
                               and p["status"] in ("RESOLVED", "MAPPED")]
                if custom_safe and not other_zones:
                    local = threshold
                elif not other_zones and not any(_near_zone(a, zone, label, threshold) for a in safe_regions):
                    local = threshold
                entry.update(matrix=base.name, matrix_line=base.line, scoped_safe_status="WRITTEN",
                             matrix_reference=selector.ruleKeyValue["SAFE"] if custom_safe else safe_ref,
                             source_row_mil=list(own.content[7]), applied_row_mil=list(effective.content[7]),
                             local_clearance_before_mm=value(one(zone, "connect_pads"), "clearance"),
                             local_clearance_after_mm=local)
                scheduled.append((zone, local))
        if "scoped_safe_status" not in entry:
            block("SAFE", "clearance assignment or higher-priority overlap is unresolved", zone=name,
                  source_id=entry["source_id"], line=entry["line"])
        if conn and not region_connection:
            ctx = conn.context
            replacements = {}
            original_layers = {}
            # The supplied custom connection is read without a layer
            # argument by the source pour worker. NET and REGION lookup
            # pass the destination copper layer and can use its override.
            lookup_layer = REFERENCE_LAYER if custom_connection else layer
            for section in ("sglPad", "mulPad", "track"):
                table = getattr(ctx, section, None)
                if table is not None and (row := _rule_table(table, lookup_layer)):
                    replacements[section] = replace(table, content=(replace(row, layerId=layer),))
                    original_layers[section] = row.layerId
                elif table is not None:
                    replacements[section] = replace(table, content=())
            start = len(active.rules)
            _connections(active, replace(conn, context=replace(ctx, **replacements)), entry)
            for item in active.rules[start:]:
                section = item["field"].split(".")[0]
                item["field"] = item["field"].replace(f"layerId={layer}", f"layerId={original_layers.get(section, layer)}")
                _guard(item, "A.NetName == B.NetName")
                if not custom_connection:
                    _guard(item, _outside(areas, label, ("A",)))
            entry.update(connection=conn.name, connection_line=conn.line,
                         connection_reference=selector.ruleKeyValue[kind] if custom_connection else connection_ref,
                         scoped_connection_status=(
                "WRITTEN" if len(active.rules)>start else "BLOCKED"), connection_table_source_layers=original_layers)
        else:
            block(kind, "higher-priority connection scope or source connection rule is unresolved", zone=name,
                  source_id=entry["source_id"], line=entry["line"])

    regional_pour_pads = apply_pour_pad_regions(active, document, model, board, areas, unresolved, block)
    regional_connections = apply_region_pad_connections(active, document, model, areas, unresolved, block)

    # Report pass-through defaults only when no selector can override them.
    margins = not any(has_scoped(kind) for kind in ("PASTE", "SOLDER"))
    if not margins:
        block("PASTE/SOLDER", "a board-wide expansion would override a scoped source selector")
    if not active.rules:
        return None
    rule_text = render_rules(active)
    floors = [_write_floor(project, *args) for args in floor_updates]
    if edge_group and any("main_outline" in rule for rule in active.rules):
        board.append(edge_group)
    board.extend(a["node"] for a in areas)
    for zone, local in scheduled:
        set_value(one(zone, "connect_pads"), "clearance", local)
    if margins:
        _margin_settings(board, model, active)
    active.errors.extend(entry["reason"] for entry in restrictions)
    return active, rule_text, floors, {"planned_before_scope_resolution": len(original.rules),
                                      "planned": original.rules,
                                      "whole_plan_blockers_before_scope_resolution": original.errors,
                                      "written": active.rules,
                                      "blocked_scopes": restrictions,
                                      "scope_areas": [{k: v for k, v in a.items() if k != "node"} for a in areas],
                                      "regional_hole_membership": regional_holes,
                                      "regional_pour_pad_membership": regional_pour_pads,
                                      "regional_pad_connections": regional_connections,
                                      "native_rule_hits": "measured separately from reopened DRC and geometry"}
