"""Translate verified PCB rule records into scoped KiCad 10.0.6 constraints."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache
from itertools import combinations
from math import floor

from ...kicad.kicad_document import nodes, one, value
from ...native.epro_zone_identity import match_source_zones
from ...source.epro2 import Epro2Error
from .drc import _condition_literal, _memberships
from .epro2_model import Copper, Differential, NetLength, NetLengthTolerance, Other, Plane
from .epro2_model import Radius, Safe, Track, pour_rule_coverage

ROW_TYPES = ("Track", "SMD pad", "PTH pad", "SMD testpoint", "PTH testpoint", "Via", "FILL / teardrop",
             "Pour / plane", "Slot region", "Copper line graphic", "Text / image", "Board edge", "Drill")
FILL_GROUP = "EPRO source fixed copper"
LINE_GROUP = "EPRO source copper line graphics"
DEFAULT_POUR_NAME = "EPRO2 default SAFE (unassigned)"
KI_BASIS = "KiCad 10.0.6 rule expressions; E2-condition-probes.json"
MATRIX_BASIS = "Paired PCB SAFE cells; E1-v2-cross-check.json and two real SAFE fixtures"


def mm(mil, multiplier=1):
    return (Decimal(str(mil)) * Decimal("0.0254") * multiplier).quantize(
        Decimal("0.000001"), rounding=ROUND_HALF_UP)


def quoted(value):
    # KiCad string equality treats wildcard characters as patterns.
    if not isinstance(value, str) or any(ch in value for ch in "*?\r\n"):
        raise Epro2Error(f"no verified literal rule condition for {value!r}")
    return "'" + _condition_literal(value) + "'"


def group_for(side, name):
    return f"{side}.memberOfGroup({quoted(name)})"


def rowscope(row, side, pours=()):
    if row == 7:
        names = " || ".join(f"{side}.Name == {quoted(name)}" for name in pours)
        return f"({side}.Type == 'Zone' && ({names}))" if names else None
    return _fixed_rowscope(row, side)


@lru_cache(maxsize=64)
def _fixed_rowscope(row, side):
    if row in (1, 2, 3, 4):
        pad_type = "SMD" if row in (1, 3) else "Through-hole"
        test = "==" if row in (3, 4) else "!="
        return (f"({side}.Type == 'Pad' && {side}.Pad_Type == '{pad_type}' && "
                f"{side}.Fabrication_Property {test} 'Test point pad')")
    conditions = {
        0: f"{side}.Type == 'Track' && {side}.Width > 0mm",
        5: f"{side}.Type == 'Via'",
        # drc_rule_condition.cpp overrides a teardrop's Type to Track, while its
        # actual ZONE property table has no Width. This was probed in both directions.
        6: (f"({side}.Type == 'Graphic' && {group_for(side, FILL_GROUP)}) || "
            f"({side}.Type == 'Track' && !({side}.Width > 0mm))"),
        9: f"{side}.Type == 'Graphic' && {group_for(side, LINE_GROUP)}",
        10: f"{side}.Type == 'Text' || {side}.Type == 'Text Box'",
        11: f"{side}.Layer == 'Edge.Cuts'",
        12: (f"{side}.Type == 'Via' || ({side}.Type == 'Pad' && "
             f"({side}.Pad_Type == 'Through-hole' || {side}.Pad_Type == 'NPTH, mechanical'))"),
    }
    return f"({conditions[row]})" if row in conditions else None


def both(first, second):
    return f"(({first('A')} && {second('B')}) || ({first('B')} && {second('A')}))"


@lru_cache(maxsize=128)
def _fixed_pair_condition(i, j):
    return both(lambda side: rowscope(i, side), lambda side: rowscope(j, side))


def net_scope(names, side):
    return "(" + " || ".join(f"{side}.NetName == {quoted(name)}" for name in names) + ")"


def layer_map(document, board):
    enabled = {item[1] for item in (one(board, "layers") or [None])[1:]}
    layers = {}
    for record in document.records:
        if record.kind != "LAYER" or not isinstance(record.identifier, tuple) or len(record.identifier) != 2:
            continue
        index = record.identifier[1]
        if type(index) is not int or record.data.get("use") is not True:
            continue
        kind = record.data.get("layerType")
        name = {("TOP", 1): "F.Cu", ("BOTTOM", 2): "B.Cu"}.get((kind, index))
        if kind in ("SIGNAL", "PLANE") and 15 <= index <= 44:
            name = f"In{index - 14}.Cu"
        if name in enabled:
            layers[index] = name
    return layers


@dataclass
class PlannedRules:
    rules: list[dict] = field(default_factory=list)
    coverage: list[dict] = field(default_factory=list)
    pours: list[dict] = field(default_factory=list)
    # Errors prevent replacing the old rule file; representational gaps have their
    # own coverage entries and are visible even in an isolated evaluation.
    errors: list[str] = field(default_factory=list)
    matrix_basis: str = MATRIX_BASIS
    via_size_comparison: dict | None = None

    def note(self, rule, path, source, status, reason, **extra):
        self.coverage.append({"type": rule.kind, "name": rule.name, "line": rule.line, "field": path,
                              "source_value": source, "status": status, "reason": reason, **extra})

    def emit(self, rule, path, field_values, label, constraint, bounds, condition=None, layer=None, *,
             inferred=False, evidence=KI_BASIS, scope=None):
        name = f"EPRO2 {rule.kind} {rule.name} {label}" + (f" {layer}" if layer else "")
        if scope:
            name += f" {scope}"
        item = {"type": rule.kind, "name": name, "source_rule": rule.name, "source_line": rule.line,
                "field": path, "source_value": field_values, "constraint": constraint,
                "bounds": {k: str(v) for k, v in bounds.items()}, "condition": condition,
                "layer": layer, "evidence": evidence,
                "status": "MAPPED_SEMANTICS_INFERRED" if inferred else "MAPPED"}
        self.rules.append(item)
        self.coverage.append(item)
        return item


def _targets(document, model, rows, board, plan, layers, renames, direct_zones, trace=None):
    selected = pour_rule_coverage(document, model, trace=trace)
    plan.pours = selected
    if not selected:
        return
    if direct_zones is not None:
        _direct_targets(selected, board, plan, layers, renames, direct_zones)
        return
    names = Counter(entry.get("pour_name") for entry in selected)
    legacy = defaultdict(list)
    for row in rows:
        if row[0] == "POUR":
            legacy[row[6]].append(row[1])
    identity = match_source_zones(rows, board, kinds=("POUR",), layer_map=layers, renames=renames)
    if identity["status"] != "success":
        plan.errors.append(f"V2 POUR association: {identity['diagnostics']}")
    targets = {entry["source_id"]: entry for entry in identity["matched"]}
    existing_names = Counter(value(zone, "name") for zone in nodes(board, "zone") if value(zone, "name"))
    for entry in selected:
        if entry["status"] != "RESOLVED":
            plan.errors.append(f"unresolved source POUR {entry}")
            continue
        name = entry["pour_name"]
        if names[name] != 1 or len(legacy[name]) != 1 or not name or name == DEFAULT_POUR_NAME:
            entry.update(status="BLOCKED", reason="POUR name does not identify one paired source outline")
        else:
            try:
                quoted(name)
                match = targets[legacy[name][0]]
                zone = nodes(board, "zone")[match["target_index"]]
                existing = value(zone, "name")
                if existing_names[name] > (existing == name):
                    raise Epro2Error("target POUR name collides with another zone")
                entry.update(v2_source_id=match["source_id"], target_index=match["target_index"],
                             target_uuid=match["target_uuid"], target_name=name, layer_id=entry["layer"],
                             target_layer=match["layer"], existing_target_name=existing,
                             max_vertex_residual_mm=match["max_vertex_residual_mm"])
            except (KeyError, ValueError) as error:
                entry.update(status="BLOCKED", reason=str(error))
        if entry["status"] == "BLOCKED":
            plan.errors.append(f"{name}: {entry['reason']}")


def _direct_targets(selected, board, plan, layers, renames, direct_zones):
    """The writer already has the exact source-to-target zone identity."""
    zones = nodes(board, "zone")
    names = Counter(value(zone, "name") for zone in zones)
    for entry in selected:
        if entry["status"] == "RESOLVED":
            try:
                name = entry["pour_name"]
                quoted(name)
                layer = layers[entry["layer"]]
                target = direct_zones[entry["source_id"]]
                matches = [(i, z) for i, z in enumerate(zones) if value(z, "uuid") == target]
                if len(matches) != 1 or names[name] != 1 or not name or name == DEFAULT_POUR_NAME:
                    raise Epro2Error("POUR name or written object identity is not unique")
                (i, zone), = matches
                net = renames.get(entry["net"], entry["net"])
                if (value(zone, "name"), value(zone, "layer"), value(zone, "net")) != (name, layer, net):
                    raise Epro2Error("POUR identity disagrees with written zone name, layer, or net")
                entry.update(target_index=i, target_uuid=target, target_name=name, target_layer=layer,
                             layer_id=entry["layer"], existing_target_name=name,
                             association="direct V3 writer object identity")
            except (KeyError, ValueError) as error:
                entry.update(status="BLOCKED", reason=str(error))
        if entry["status"] == "BLOCKED":
            plan.errors.append(f"unresolved direct POUR {entry['source_id']} at line {entry['line']}: {entry['reason']}")


def _matrix(plan, rule, source_layer, layer, *, relation, pours, all_pours, scope=None,
            qualifier=None, no_object_rows=()):
    matrix = source_layer.content
    for i, row in enumerate(matrix):
        for j, mil in enumerate(row):
            zone_cell = 7 in (i, j)
            if zone_cell != (relation == "pour"):
                continue
            path = f"safeSpacing[layerId={source_layer.layerId}].content[{i}][{j}]"
            target_mm = str(mm(mil))
            extra = {"cell": [i, j], "source_mil": mil, "target_mm": target_mm, "source_types": [ROW_TYPES[i], ROW_TYPES[j]],
                     "source_scope": scope, "no_current_object": [k for k in (i, j) if k in no_object_rows],
                     "evidence": plan.matrix_basis}
            reason = None
            if mil < 0:
                reason = "negative SAFE minimum"
            elif 8 in (i, j):
                reason = "slot region has no uniquely verified KiCad discriminator"
            elif (i, j) in ((11, 11), (12, 11)):
                reason = "no verified KiCad drill/outline or outline/outline clearance constraint"
            elif i == 12 and j in (2, 4, 5) and len({matrix[12][k] for k in (2, 4, 5)}) != 1:
                reason = "KiCad evaluates clearance conditions in both orders; distinct drill/copper roles alias here"
            if reason:
                plan.note(rule, path, mil, "BLOCKED", reason, **extra)
                if mil < 0:
                    plan.errors.append(f"{rule.name}: {path}: {reason}")
                continue
            if zone_cell and (i, j) == (7, 7):
                condition = both(lambda side: rowscope(7, side, pours), lambda side: rowscope(7, side, all_pours))
            elif zone_cell:
                condition = both(lambda side: rowscope(i, side, pours), lambda side: rowscope(j, side, pours))
            else:
                condition = _fixed_pair_condition(i, j)
            if qualifier:
                condition = f"({condition} && {qualifier})"
            constraint = ("hole_to_hole" if (i, j) == (12, 12) else
                          {11: "edge_clearance", 12: "hole_clearance"}.get(i, "clearance"))
            emitted = plan.emit(rule, path, mil, f"[{i},{j}] {ROW_TYPES[i]}×{ROW_TYPES[j]}",
                                constraint, {"min": target_mm}, condition, layer, evidence=plan.matrix_basis, scope=scope)
            emitted.update(extra)
            from .matrix_ir import remember
            remember(emitted, pours=pours, all_pours=all_pours, qualifier=qualifier, relation=relation)


def _linkages(model, rows, renames):
    members = _memberships(rows)
    v3_pairs = defaultdict(list)
    for net in model.nets:
        if net.equalLengthGroupName:
            members["EQ_LEN_GRP"].setdefault(net.equalLengthGroupName, []).append(net.name)
        if net.differentialName:
            v3_pairs[net.differentialName].append(net)
    targets = {}
    for kind, groups in members.items():
        for name, source_nets in groups.items():
            targets[kind, name] = sorted({renames.get(net, net) for net in source_nets})
    for net in model.nets:
        if net.name:
            targets["NET", net.name] = [renames.get(net.name, net.name)]
    return targets, v3_pairs


def _track_rules(plan, rule, table, layers, condition, scope, prefix):
    for width in table.content:
        label = f"{prefix}[layerId={width.layerId}]"
        if table.isOpen is False or width.layerId not in layers:
            plan.note(rule, label, vars(width), "BLOCKED", "track rule layer is unavailable or disabled")
            continue
        plan.emit(rule, label, vars(width), "track width", "track_width",
                  {"min": mm(width.stroMin), "opt": mm(width.stroDef), "max": mm(width.stroMax)},
                  condition, layers[width.layerId], scope=scope)


_SIZE_STEP_NM = 2540  # 0.1 mil on KiCad's integer-nanometre grid.


def size_check_bucket(size_mil):
    # The worker calls nt(value_in_10mil_pixels, 2).
    scaled = size_mil / 10 * 100 + 1e-10
    whole = floor(scaled)
    return whole + int(scaled - whole >= .5)


def size_check_window(minimum_mil, maximum_mil):
    """Invert the source size comparison on KiCad's inclusive integer-nm grid."""
    max_internal_distance = (1 << 31) - 1
    if not 0 <= minimum_mil <= maximum_mil <= max_internal_distance / 25400:
        return None
    low, high = size_check_bucket(minimum_mil), size_check_bucket(maximum_mil)
    half = _SIZE_STEP_NM // 2
    # Half-up includes the lower half step. The upper half step belongs
    # to the next (rejected) bucket, so KiCad's inclusive maximum is 1 nm below.
    upper = high * _SIZE_STEP_NM + half - 1
    if upper > max_internal_distance:
        return None
    return {"step_nm": _SIZE_STEP_NM, "rule_buckets": [low, high],
            "min_nm": max(0, low * _SIZE_STEP_NM - half), "max_nm": upper}


def via_check_bucket(radius_mil):
    return size_check_bucket(2 * radius_mil)


def _via_check_window(minimum_radius, maximum_radius):
    return size_check_window(2 * minimum_radius, 2 * maximum_radius)


def _radius_rules(plan, rule, cond, scope):
    comparison = plan.via_size_comparison
    for label, fields, target in (("outer", ("minRadius", "defRadius", "maxRadius"), "via_diameter"),
                                  ("inner", ("minInner", "defInner", "maxInner"), "hole_size")):
        values = {key: getattr(rule.context, key) for key in fields}
        bounds = {limit: mm(values[key], 2) for limit, key in zip(("min", "opt", "max"), fields)}
        path = " / ".join(fields)
        via = rowscope(5, "A")
        if not comparison or not comparison["enabled"]:
            plan.emit(rule, path, values, label, target, bounds, cond(via), scope=scope)
            continue
        ambiguous_objects = comparison.get("unrepresentable_dimensions", {}).get(target)
        if ambiguous_objects:
            plan.note(rule, path, values, "BLOCKED", "source via diameter changes rounding bucket at 1 nm resolution",
                      source_vias=ambiguous_objects)
            plan.emit(rule, path, values, label, target, bounds, cond(via), scope=scope)
            continue
        window = _via_check_window(values[fields[0]], values[fields[2]])
        if window is None:
            plan.note(rule, path, values, "BLOCKED", "unverified radius bounds for source comparison precision")
            plan.emit(rule, path, values, label, target, bounds, cond(via), scope=scope)
            continue
        plan.emit(rule, path, values, label + " other via types", target, bounds,
                  cond(f"{via} && A.Via_Type != 'Through'"), scope=scope)
        updated = {**bounds, "min": Decimal(window["min_nm"]).scaleb(-6),
                   "max": Decimal(window["max_nm"]).scaleb(-6)}
        item = plan.emit(rule, path, values, label, target, updated, cond(f"{via} && A.Via_Type == 'Through'"),
                         scope=scope, inferred=comparison["evidence_level"] != "SOURCE_SEMANTICS_VERIFIED",
                         evidence=comparison["basis"])
        item["through_via_comparison"] = {**window, "rule_bounds_mm_before": {k: str(v) for k, v in bounds.items()},
                                         "source_editor_version": comparison["editor_version"]}


def _scalar_rules(plan, rule, layers, qualifier=None, scope=None, *, length_group=False):
    ctx = rule.context
    cond = lambda base: f"({base} && {qualifier})" if qualifier else base
    if isinstance(ctx, Track):
        _track_rules(plan, rule, ctx.track, layers, cond(rowscope(0, "A")), scope, "track.content")
    elif isinstance(ctx, Radius):
        _radius_rules(plan, rule, cond, scope)
    elif isinstance(ctx, Other):
        if ctx.holeClearance > 0:
            plan.emit(rule, "holeClearance", ctx.holeClearance, "hole to hole", "hole_to_hole",
                      {"min": mm(ctx.holeClearance)}, qualifier, inferred=True, scope=scope)
        else:
            plan.note(rule, "holeClearance", ctx.holeClearance, "NOT_APPLICABLE", "zero minimum")
        if ctx.deviceClearance > 0:
            plan.note(rule, "deviceClearance", ctx.deviceClearance, "BLOCKED",
                      "source component outline has no equivalent KiCad courtyard; source mapping is unverified")
        else:
            plan.note(rule, "deviceClearance", ctx.deviceClearance, "NOT_APPLICABLE", "zero minimum")
        plan.note(rule, "thru2SmdClearance", ctx.thru2SmdClearance,
                  "BLOCKED" if ctx.thru2SmdClearance else "NOT_APPLICABLE",
                  "unverified source clearance scope" if ctx.thru2SmdClearance else "zero minimum")
    elif isinstance(ctx, NetLength):
        vals = {"min": ctx.netLenMin, "max": ctx.netLenMax}
        limits = {key: mm(val) for key, val in vals.items() if val}
        if limits:
            plan.emit(rule, "netLenMin / netLenMax", vals, "net length", "length", limits, qualifier, scope=scope)
        else:
            plan.note(rule, "netLenMin / netLenMax", vals, "NOT_APPLICABLE", "zero or null limits")
    elif isinstance(ctx, NetLengthTolerance):
        if length_group and ctx.netLengthTolerance:
            plan.emit(rule, "netLengthTolerance", ctx.netLengthTolerance, "length group skew", "skew",
                      {"max": mm(ctx.netLengthTolerance)}, qualifier, inferred=True, scope=scope)
        else:
            plan.note(rule, "netLengthTolerance", ctx.netLengthTolerance,
                      "NOT_APPLICABLE", "no bound equal-length group or zero tolerance")


def _differential(plan, rule, layers, members, scope):
    pair = both(lambda a: net_scope(members[:1], a), lambda a: net_scope(members[1:], a))
    ctx = rule.context
    _track_rules(plan, rule, ctx.stroWidth, layers, f"{rowscope(0, 'A')} && {net_scope(members, 'A')}",
                 scope, "stroWidth.content")
    for gap in ctx.spacing.content:
        field = f"spacing.content[layerId={gap.layerId}]"
        if gap.layerId not in layers or ctx.spacing.isOpen is False:
            plan.note(rule, field, vars(gap), "BLOCKED", "differential rule layer unavailable or disabled")
            continue
        layer = layers[gap.layerId]
        plan.emit(rule, field, vars(gap), "gap", "diff_pair_gap", {"min": mm(gap.spacMin), "opt": mm(gap.spacDef)},
                  f"AB.isCoupledDiffPair() && {pair}", layer, scope=scope)
        cond = f"AB.isCoupledDiffPair() && {rowscope(0, 'A')} && {rowscope(0, 'B')} && {pair}"
        internal = plan.emit(rule, field + ".spacMin", gap.spacMin, "internal clearance", "clearance",
                             {"min": mm(gap.spacMin)}, cond, layer, scope=scope)
        internal["source_differential_gap_mil"] = gap.spacMin
    if ctx.differPairLenTolerMax > 0:
        # Skew evaluates individual paths before comparing the two members.
        item = plan.emit(rule, "differPairLenTolerMax", ctx.differPairLenTolerMax, "pair skew", "skew",
                         {"max": mm(ctx.differPairLenTolerMax)}, net_scope(members, "A"), inferred=True, scope=scope)
        item["source_differential_members"] = list(members)
    else:
        plan.note(rule, "differPairLenTolerMax", 0, "NOT_APPLICABLE", "zero tolerance")


def _connections(plan, rule, entry):
    ctx = rule.context
    zone = entry["target_name"]
    b = rowscope(7, "B", (zone,))
    layer = entry["target_layer"]
    layer_id = entry["layer_id"]
    for section, pad_type in (("sglPad", "SMD"), ("mulPad", "Through-hole")):
        table = getattr(ctx, section, None)
        if table is None:
            continue
        config = [row for row in table.content if row.layerId == layer_id]
        field = f"{section}.content[layerId={layer_id}]"
        if not config:
            # SMD cannot appear on an internal copper layer.
            state = "NOT_APPLICABLE" if section == "sglPad" and layer.startswith("In") else "BLOCKED"
            plan.note(rule, field, None, state, "no applicable layer setting", source_scope=zone)
            continue
        connection, = config
        a = f"(A.Type == 'Pad' && A.Pad_Type == '{pad_type}')"
        if table.isOpen is False:
            plan.note(rule, field, vars(connection), "BLOCKED", "connection table disabled", source_scope=zone)
            continue
        cond = f"{a} && {b}"
        solid = connection.connType == "DIRECT"
        if not solid and connection.spoWidth <= 0:
            plan.note(rule, field, vars(connection), "BLOCKED", "source requires automatic spoke width", source_scope=zone)
            continue
        item = plan.emit(rule, field + ".connType", connection.connType, section + " connection", "zone_connection",
                         {"style": "solid" if solid else "thermal_reliefs"}, cond, layer, scope=zone)
        item["source_scope"] = zone
        for src_field, target in (("spoWidth", "thermal_spoke_width"), ("spoSpac", "thermal_relief_gap"),
                                  ("spoAng", None)):
            setting = getattr(connection, src_field)
            if solid:
                plan.note(rule, field + "." + src_field, setting, "NOT_APPLICABLE", "direct connection", source_scope=zone)
            elif target is None:
                plan.note(rule, field + "." + src_field, setting, "BLOCKED",
                          "KiCad has a pad property but no zone-scoped spoke angle", source_scope=zone)
            else:
                plan.emit(rule, field + "." + src_field, setting, section + " " + target, target, {"min": mm(setting)},
                          cond, layer, scope=zone)
    if isinstance(ctx, Copper):
        for track in ctx.track.content:
            if track.layerId == layer_id:
                plan.note(rule, f"track.content[layerId={layer_id}].connType", track.connType,
                          "NOT_APPLICABLE" if track.connType == "DIRECT" else "BLOCKED",
                          "KiCad tracks already connect directly; track thermal is unsupported", source_scope=zone)


def plan_rules(document, model, rows, board, *, renames=None, direct_zones=None, via_size_comparison=None,
               pour_trace=None):
    """Create an inert plan. No KiCad rule or project is changed here."""
    plan = PlannedRules(via_size_comparison=via_size_comparison)
    if direct_zones is not None:
        plan.matrix_basis = "Effective .epro2 PCB SAFE record; KiCad 10.0.6 condition probes"
    if model.blocked:
        plan.errors.extend(d["reason"] if "reason" in d else str(d) for d in model.diagnostics)
        return plan
    renames = renames or {}
    layers = layer_map(document, board)
    _targets(document, model, rows, board, plan, layers, renames, direct_zones, trace=pour_trace)
    lookup = {(r.kind, r.name): r for r in model.rules}
    default = {r.kind: r for r in model.rules if r.default}
    selected = [p for p in plan.pours if p["status"] == "RESOLVED" and p.get("target_name")]
    all_pours = tuple(sorted({p["target_name"] for p in selected} | {DEFAULT_POUR_NAME}))
    have_testpoints = any(value(pad, "property") == "pad_prop_testpoint"
                          for fp in nodes(board, "footprint") for pad in nodes(fp, "pad"))
    absent = () if have_testpoints else (3, 4)
    membership, pairs = _linkages(model, rows, renames)
    default_safe = default.get("SAFE")
    if not default_safe:
        plan.errors.append("no default SAFE rule")
        return plan
    default_pours = tuple(sorted(p["target_name"] for p in selected if p["matrix"] == default_safe.name))
    for record in default_safe.context.safeSpacing:
        layer = None if default_safe.context.isForAll == "ALL" else layers.get(record.layerId)
        if not record.isOpen or layer is None and default_safe.context.isForAll != "ALL":
            plan.errors.append(f"default SAFE layer {record.layerId} unavailable or disabled")
            continue
        _matrix(plan, default_safe, record, layer, relation="objects", pours=(), all_pours=all_pours,
                no_object_rows=absent)
        _matrix(plan, default_safe, record, layer, relation="pour", pours=default_pours or (DEFAULT_POUR_NAME,),
                all_pours=all_pours, scope="default pours", no_object_rows=absent)
    memberships = sorted(model.selectors, key=lambda s: ({"NET_CLASS": 0, "NET": 1, "DIFF_PAIR": 2, "EQ_LEN_GRP": 2,
                                                         "POUR": 3, "REGION": 4}[s.target_type], s.ruleOrder, s.line))
    scalar = (Track, Radius, Other, NetLength, NetLengthTolerance)
    for rule in default.values():
        if isinstance(rule.context, scalar):
            _scalar_rules(plan, rule, layers)
    for selected_rule in memberships:
        kind, target = selected_rule.target_type, selected_rule.target
        if kind == "POUR":
            # The per-zone resolver handles SAFE and COPPER/PLANE independently.
            for typ, referred in (selected_rule.ruleKeyValue.items()):
                if typ not in ("SAFE", "COPPER", "PLANE"):
                    plan.errors.append(f"unverified {typ} scope at POUR selector line {selected_rule.line}: {referred}")
            continue
        for typ, name in selected_rule.ruleKeyValue.items():
            rule = default.get(typ) if name in ("", "default") else lookup.get((typ, name))
            nets = membership.get((kind, target), ())
            if not rule or not nets or kind == "REGION":
                plan.errors.append(f"unresolved {typ} selector target {kind} {target!r} at line {selected_rule.line}")
                continue
            if typ == "DIFFER_ENTAIL" and kind == "DIFF_PAIR":
                continue
            qualifier = net_scope(nets, "A")
            scope = f"{kind} {target}"
            if isinstance(rule.context, Safe):
                for record in rule.context.safeSpacing:
                    layer = None if rule.context.isForAll == "ALL" else layers.get(record.layerId)
                    if not record.isOpen or layer is None and rule.context.isForAll != "ALL":
                        plan.errors.append(f"unverified SAFE selector layer {record.layerId} at {selected_rule.line}")
                        continue
                    scope_on_either_side = f"({qualifier} || {net_scope(nets, 'B')})"
                    _matrix(plan, rule, record, layer, relation="objects", pours=(), all_pours=all_pours, scope=scope,
                            qualifier=scope_on_either_side, no_object_rows=absent)
            elif isinstance(rule.context, scalar):
                _scalar_rules(plan, rule, layers, qualifier, scope, length_group=kind == "EQ_LEN_GRP")
            else:
                plan.errors.append(f"unverified {typ} rule scope at selector line {selected_rule.line}")
    pair_refs = {s.target: s.ruleKeyValue.get("DIFFER_ENTAIL") for s in memberships if s.target_type == "DIFF_PAIR"}
    for pair, group in sorted(pairs.items()):
        if len(group) != 2 or {n.isPositiveNet for n in group} != {True, False}:
            plan.errors.append(f"non-unique pair polarity for {pair!r}")
            continue
        names = sorted(renames.get(n.name, n.name) for n in group)
        ref = pair_refs.get(pair)
        rule = default.get("DIFFER_ENTAIL") if ref in (None, "", "default") else lookup.get(("DIFFER_ENTAIL", ref))
        if not rule or len(set(names)) != 2:
            plan.errors.append(f"unresolved differential rule or aliases for {pair!r}")
            continue
        _differential(plan, rule, layers, names, pair)
    for first, second in combinations(selected, 2):
        if (first["target_layer"] == second["target_layer"] and first["net"] != second["net"]
                and first["clearance_row_mil"][7] != second["clearance_row_mil"][7]):
            plan.errors.append(f"unverified clearance priority between {first['pour_name']} and {second['pour_name']}")
    for entry in selected:
        rule = lookup["SAFE", entry["matrix"]]
        if rule.name != default_safe.name:
            record, = [item for item in rule.context.safeSpacing
                       if rule.context.isForAll == "ALL" or item.layerId == entry["layer_id"]]
            _matrix(plan, rule, record, entry["target_layer"], relation="pour", pours=(entry["target_name"],),
                    all_pours=all_pours, scope=entry["target_name"], no_object_rows=absent)
        connection = next(r for r in model.rules if r.line == entry["connection_line"])
        _connections(plan, connection, entry)
    for rule in model.rules:
        if isinstance(rule.context, (Plane, Copper)) and not any(p["connection_line"] == rule.line for p in selected):
            plan.note(rule, "ruleContext", vars(rule.context), "NOT_APPLICABLE", "no POUR or plane references this rule")
        elif isinstance(rule.context, Safe) and not any(r.get("source_rule") == rule.name and r["type"] == "SAFE"
                                                       for r in plan.rules):
            plan.note(rule, "safeSpacing", [r.content for r in rule.context.safeSpacing], "NOT_APPLICABLE",
                      "unused SAFE rule")
    return plan
