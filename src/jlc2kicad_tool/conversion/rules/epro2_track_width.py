"""Map the ordinary EPRO2 track comparator after the nominal project rules are set."""
from collections import Counter, defaultdict
from decimal import Decimal

from ..pcb.epro2_geometry import mil
from ...source.epro2 import Epro2Error
from .epro2_map import layer_map, mm, net_scope, quoted, rowscope, size_check_bucket, size_check_window
from .epro2_scoped import SCOPED_EDITOR, _rule_table


def apply_track_width_comparison(plan, document, model, board, renames, editor_version):
    """Keep nominal rules as fallbacks and only override proven net/layer combinations."""
    if editor_version != SCOPED_EDITOR or model.blocked:
        return None
    rule_by_name = {r.name: r for r in model.rules if r.kind == "TRACK"}
    default = next((r for r in rule_by_name.values() if r.default), None)
    if default is None:
        return None

    blocked = []
    report = {"editor_version": editor_version, "ordinary_width_rules": [], "blocked": blocked}
    selectors = {}
    for selector in model.selectors:
        if "TRACK" not in selector.ruleKeyValue:
            continue
        if selector.target_type not in ("NET_CLASS", "NET") or selector.ruleOrder != 4:
            blocked.append({"selector_line": selector.line, "target": selector.target,
                            "reason": "unsupported higher-priority ordinary TRACK selector"})
            return report
        selectors[selector.target_type, selector.target] = selector.ruleKeyValue["TRACK"]

    layers = layer_map(document, board)
    track_records = [r for r in document.records if r.kind in ("LINE", "ARC") and r.data.get("netName")
                     and r.data.get("layerId") in layers]
    # KiCad tests NetName as a wildcard pattern. Unquoted pattern characters and
    # target names shared by multiple source nets cannot express exclusive membership.
    declared = {net.name for net in model.nets}
    referenced = {r.data.get("netName") or r.data.get("padNet") for r in document.records
                  if isinstance(r.data, dict)}
    source_names = declared | {n for n in referenced if isinstance(n, str) and n}
    target_counts = Counter(renames.get(n, n).casefold() for n in source_names)
    assigned = {}
    for net in model.nets:
        if not net.name or net.differentialName:
            continue
        target = renames.get(net.name, net.name)
        try:
            quoted(target)
            if target_counts[target.casefold()] != 1:
                raise Epro2Error("ordinary net alias is not unique in the target")
        except Epro2Error as error:
            blocked.append({"net": net.name, "net_line": net.line, "reason": str(error)})
            continue
        name = selectors.get(("NET", net.name), selectors.get(("NET_CLASS", net.netType)))
        rule = default if name in (None, "", "default") else rule_by_name.get(name)
        if rule is None:
            blocked.append({"net": net.name, "source_rule": name, "reason": "unresolved ordinary TRACK rule"})
            continue
        for layer in layers:
            width = _rule_table(rule.context.track, layer)
            if width is not None:
                assigned[net.name, layer] = (rule, width)

    # Widths are written unchanged, apart from the unavoidable 1 nm storage grid.
    # An object immediately across an interval edge can collapse onto the same
    # KiCad width. In that scope keep the nominal fallback and identify the loss.
    rejected = set()
    windows = {width: size_check_window(width.stroMin, width.stroMax) for _, width in assigned.values()}
    for row in track_records:
        key = (row.data["netName"], row.data["layerId"])
        if key[0] not in declared:
            blocked.append({"net": key[0], "layer": layers[key[1]], "source_id": row.identifier,
                            "source_line": row.line, "reason": "no NET declaration establishes ordinary TRACK scope"})
            continue
        if key not in assigned:
            continue
        rule, width = assigned[key]
        source = row.data.get("width")
        if type(source) not in (int, float) or not 0 < source <= ((1 << 31) - 1) / 25400:
            continue  # Invalid widths are diagnosed by the board writer.
        if row.data.get("ruleName"):
            rejected.add(key)
            blocked.append({"net": key[0], "layer": layers[key[1]], "source_id": row.identifier,
                            "source_line": row.line, "reason": "unverified track object rule override"})
            continue
        window = windows[width]
        if window is None:
            continue
        stored_nm = round(mil(source) * 1_000_000)
        low, high = window["rule_buckets"]
        source_pass = low <= size_check_bucket(source) <= high
        target_pass = window["min_nm"] <= stored_nm <= window["max_nm"]
        if source_pass != target_pass:
            rejected.add(key)
            blocked.append({"net": key[0], "layer": layers[key[1]], "source_rule": rule.name,
                            "source_rule_line": rule.line, "source_line": row.line, "source_id": row.identifier,
                            "width_mil": source, "kicad_width_nm": stored_nm, "source_accepts": source_pass,
                            "target_would_accept": target_pass, "reason": "1 nm quantization changes TRACK decision"})

    per_layer = defaultdict(list)
    for (net, layer), (rule, width) in assigned.items():
        if (net, layer) not in rejected:
            per_layer[rule, width, layer].append(renames.get(net, net))
    scopes = defaultdict(list)
    for (rule, width, layer), names in per_layer.items():
        scopes[rule, width, tuple(sorted(names))].append(layer)
    for (rule, width, names), layer_ids in scopes.items():
        window = windows[width]
        if window is None:
            blocked.append({"source_rule_line": rule.line, "source_layer": width.layerId,
                            "reason": "TRACK comparison bounds exceed the KiCad dimension range"})
            continue
        optimum = mm(width.stroDef)
        if not window["min_nm"] <= optimum.scaleb(6) <= window["max_nm"]:
            blocked.append({"source_rule_line": rule.line, "source_layer": width.layerId,
                            "reason": "nominal routing width is outside the representable TRACK interval"})
            continue
        bounds = {"min": Decimal(window["min_nm"]).scaleb(-6), "opt": optimum,
                  "max": Decimal(window["max_nm"]).scaleb(-6)}
        labels = [None] if set(layer_ids) == layers.keys() else [layers[i] for i in sorted(layer_ids)]
        for label in labels:
            condition = f"{rowscope(0, 'A')} && {net_scope(names, 'A')}"
            item = plan.emit(rule, f"track.content[layerId={width.layerId}]", vars(width),
                             "rounded ordinary width", "track_width", bounds, condition, label,
                             evidence="3.2.149.88089769 ordinary LINE/ARC checkTrackWidth and TRACK layer lookup")
            item["ordinary_track_comparison"] = dict(window, source_mil=[width.stroMin, width.stroMax],
                                                     target_nets=names, source_layers=sorted(layer_ids))
            report["ordinary_width_rules"].append(item["name"])
    return report
