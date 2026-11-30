"""Translate only source-proven direct copper connections, per POUR."""
from collections import Counter, defaultdict
from copy import deepcopy

from ...kicad.kicad_document import S, nodes, one, value
from ...native.epro_zone_identity import match_source_zones
from ..repair.epro_precision import COPPER_LAYERS
from ...source.epro_net_audit import pcb_document_records

BASIS = "Source editor screenshots and V2 RULE 7 [3], [7], [8]; [1] and [2] are unverified"


def direct_connection(rule):
    data = rule[4]
    return (isinstance(data, list) and len(data) == 12 and data[0] in ("mil", "mm")
            and all(type(data[i]) in (float, int) for i in (3, 7, 8))
            and (data[3], data[7], data[8]) == (1, 0, 1))


def plan_zone_connections(rows, board, *, identities=None, renames=None, native_projection=False):
    """Resolve the effective rule for each source POUR, without guessing thermals."""
    rows = pcb_document_records(rows)
    rules = [r for r in rows if r[0] == "RULE" and len(r) == 5 and str(r[1]) == "7" and r[3] in (0, 1)]
    defaults = [r for r in rules if r[3] == 1]
    pours = [r for r in rows if r[0] == "POUR"]
    layers = {COPPER_LAYERS[r[1]]: r for r in rows if r[0] == "LAYER" and len(r) > 4 and r[4]
              and r[1] in COPPER_LAYERS}
    inner_planes = {k for k, layer in layers.items() if k.startswith("In") and layer[2] != "SIGNAL"}
    selectors = defaultdict(list)
    other_selectors = []
    for row in rows:
        if row[0] != "RULE_SELECTOR" or len(row) != 4 or not isinstance(row[3], dict) or "7" not in row[3]:
            continue
        target = row[1]
        if isinstance(target, list) and len(target) == 2 and target[0] == "POUR":
            selectors[str(target[1])].append(row)
        else:
            other_selectors.append(row)

    zones = [z for z in nodes(board, "zone")
             if not one(z, "keepout") and str(value(z, "layer")).endswith(".Cu")]
    report = {"actions": [], "zones": [], "blocked": [], "basis": BASIS,
              "rule_6": {"status": "blocked" if inner_planes else "not_applicable",
                         "source_layers": [layers[k] for k in sorted(inner_planes)],
                         "rules": [r for r in rows if r[0] == "RULE" and str(r[1]) == "6"]}}
    by_id = defaultdict(list)
    for item in (identities or {}).get("objects", []):
        source = str(item.get("source_identity", ""))
        if source.startswith("POUR:"):
            by_id[source.split(":", 1)[1]].append(str(item["uuid"]))
    if pours and any(not by_id[str(r[1])] for r in pours):
        associations = match_source_zones(rows, board, kinds=("POUR",), layer_map=COPPER_LAYERS, renames=renames)
        targets = Counter(x["target_uuid"] for x in associations["matched"])
        for match in associations["matched"]:
            key = str(match["source_id"])
            if not by_id[key] and targets[match["target_uuid"]] == 1:
                by_id[key].append(match["target_uuid"])
        report["identity_diagnostics"] = associations["diagnostics"]
    claimed = Counter(uid for ids in by_id.values() for uid in ids)

    incompatible = defaultdict(list)
    for footprint in nodes(board, "footprint"):
        for pad in nodes(footprint, "pad"):
            mode = value(pad, "zone_connect", -1)
            if mode not in (-1, 2):
                incompatible[str(value(pad, "net"))].append(pad)

    def blocked(reason, **evidence):
        report["blocked"].append({"status": "blocked", "reason": reason, **evidence})

    report["other_selectors_not_mapped"] = other_selectors

    def apply(zone, rule, **evidence):
        uid = str(value(zone, "uuid"))
        layer = value(zone, "layer")
        local = incompatible[str(value(zone, "net"))]
        if layer in inner_planes:
            blocked("inner_plane_connection_mapping_unverified", zone_uuid=uid, layer=layer, **evidence)
            return
        if local and any(layer in (one(p, "layers") or []) or "*.Cu" in (one(p, "layers") or []) for p in local):
            blocked("pad_connection_override_conflicts_with_solid_rule", zone_uuid=uid, **evidence)
            return
        old = one(zone, "connect_pads")
        if old is None:
            blocked("missing_zone_connection_record", zone_uuid=uid, **evidence)
            return
        after = [S("connect_pads"), S("yes"), *(deepcopy(c) for c in old[1:] if isinstance(c, list))]
        report["zones"].append({"zone_uuid": uid, "layer": layer, "rule": rule, "target": "connect_pads yes",
                                "status": "already_direct" if old == after else "mapped", **evidence})
        if old != after:
            report["actions"].append({"kind": "zone", "uuid": uid, "field": "connect_pads",
                                      "before": deepcopy(old), "after": after, "evidence": rule})

    by_uuid = defaultdict(list)
    for zone in zones:
        by_uuid[str(value(zone, "uuid"))].append(zone)
    pour_counts = Counter(str(row[1]) for row in pours)
    for row in pours:
        sid = str(row[1])
        if pour_counts[sid] != 1:
            blocked("duplicate_source_POUR_id", source_id=sid)
            continue
        named = selectors[sid]
        if not named and other_selectors:
            blocked("non_POUR_RULE_7_scope_unverified", source_id=sid)
            continue
        chosen = defaults
        if named:
            names = {str(r[3]["7"]) for r in named}
            chosen = [r for r in rules if r[2] in names] if len(names) == 1 else []
        if len(chosen) != 1:
            blocked("missing_or_conflicting_effective_RULE_7", source_id=sid, selectors=named, rules=chosen)
            continue
        rule, = chosen
        if not direct_connection(rule):
            blocked("copper_region_connection_unverified", source_id=sid, selectors=named, rule=rule)
            continue
        ids = by_id[sid]
        if len(ids) != 1 or claimed[ids[0]] != 1 or len(by_uuid[ids[0]]) != 1:
            blocked("unique_source_POUR_identity_required", source_id=sid, rule=rule, candidates=ids)
            continue
        zone, = by_uuid[ids[0]]
        if (value(zone, "layer") != COPPER_LAYERS.get(row[4]) or
                value(zone, "net") != (renames or {}).get(row[3], row[3])):
            blocked("source_POUR_layer_or_net_differs", source_id=sid, rule=rule, zone_uuid=ids[0])
            continue
        apply(zone, rule, source_id=sid, selectors=named)

    if native_projection and not inner_planes and not other_selectors and not any(selectors.values()):
        # Preserve the native rule transaction's uniform direct policy for
        # temporary copper FILL zones that are replaced by fixed graphics.
        # Never infer that an unassociated POUR has a selector-specific rule.
        if len(defaults) != 1:
            blocked("missing_or_conflicting_default_rule_7", rules=defaults)
        elif not direct_connection(defaults[0]):
            blocked("copper_region_connection_unverified", source_rule=defaults[0])
        else:
            seen = {a["zone_uuid"] for a in report["zones"]}
            for zone in zones:
                uid = str(value(zone, "uuid"))
                if uid not in seen and uid not in claimed and not one(zone, "attr"):
                    apply(zone, defaults[0], policy="uniform native FILL projection")
    elif inner_planes and not pours:
        blocked("inner_plane_connection_mapping_unverified", active_layers=report["rule_6"]["source_layers"])
    elif native_projection and any(selectors.values()) and not pours:
        blocked("copper_region_selector_override_unverified", selectors=dict(selectors))
    return report
