"""Use explicit board instance lineage and exact pin partitions for schematic fields."""
from collections import defaultdict
import re

from ...source.epro2_design import by_parent, component, meta


def placed_footprints(instances):
    claims = defaultdict(list)
    for inst, footprint in instances.values():
        if inst.identity and inst.ref:
            claims[inst.identity, inst.ref].append((inst, footprint))
    return {key: rows[0] for key, rows in claims.items() if len(rows) == 1}


def placed_library(inst, claims):
    match = claims.get((inst.identity, inst.ref))
    if not match or not inst.footprint:
        return inst.footprint
    board, footprint = match
    if not inst.attrs.get("Device") or board.attrs.get("Device") != inst.attrs["Device"]:
        return inst.footprint
    origin = meta(footprint).get("source")
    lineage = origin.split("|") if isinstance(origin, str) else []
    if len(lineage) == 2 and lineage[0] == inst.footprint and lineage[1]:
        return footprint.uuid
    return inst.footprint


def pinless_mounts(design, instances, pads):
    """Find single-hole, electrically unassigned footprints with one matching sheet instance."""
    claims = placed_footprints(instances)
    candidates = {}
    binding_counts = defaultdict(int)
    for record in design.pcb.records:
        if record.kind == "PAD_NET" and isinstance(record.identifier, tuple) and len(record.identifier) >= 2:
            binding_counts[record.identifier[1]] += 1
    for ident, (inst, fp) in instances.items():
        key = inst.identity, inst.ref
        if key not in claims or not inst.symbol or not inst.attrs.get("Device"):
            continue
        holes = [r for r in fp.records if r.kind == "VIA"]
        if len(holes) != 1 or any(r.kind == "PAD" for r in fp.records):
            continue
        hole, = holes
        bindings = pads.get(ident, {})
        if (binding_counts[ident] != 1 or set(bindings) != {hole.identifier} or bindings[hole.identifier].data.get("padNet") != ""
                or hole.data.get("netName") != "" or hole.data.get("viaType") != "NORMAL"
                or not isinstance(hole.data.get("holeDiameter"), (float, int))
                or hole.data["holeDiameter"] <= 0 or hole.data["holeDiameter"] != hole.data.get("viaDiameter")
                or any(isinstance(r.data, dict) and r.data.get("netName") for r in fp.records)):
            continue
        candidates[key] = inst
    if not candidates:
        return set()
    matches = defaultdict(list)
    for page in design.pages:
        attrs = by_parent(page)
        for row in page.records:
            if row.kind != "COMPONENT":
                continue
            try:
                inst = component(design, row, attrs[row.identifier])
            except (ValueError, KeyError, TypeError):
                continue  # placed_components reports the unresolved source row.
            key = inst.identity, inst.ref
            if key in candidates:
                matches[key].append((page.uuid, inst))
    accepted = set()
    for key, rows in matches.items():
        if len(rows) != 1:
            continue
        page_id, inst = rows[0]
        board = candidates[key]
        if (inst.symbol == board.symbol and inst.footprint == board.footprint
                and inst.attrs.get("Device") == board.attrs["Device"] and inst.attrs.get("Convert to PCB") == "yes"):
            accepted.add((page_id, inst.row.identifier))
    return accepted


def anonymous_names(groups, pcb_pins, reserved, renames=None):
    renames = renames or {}
    by_net = defaultdict(set)
    for pin, net in pcb_pins.items():
        by_net[net].add(pin)
    candidates = {}
    for group, pins in groups.items():
        nets = {pcb_pins.get(pin) for pin in pins}
        if len(nets) != 1:
            continue
        net = next(iter(nets))
        target = renames.get(net, net)
        if (net and net not in reserved and target not in reserved and re.fullmatch(r"[A-Za-z0-9_.$+/\-]+", target)
                and pins == by_net[net]):
            candidates[group] = net
    counts = defaultdict(int)
    for net in candidates.values():
        counts[renames.get(net, net)] += 1
    return {group: net for group, net in candidates.items() if counts[renames.get(net, net)] == 1}


def symbol_link(matches):
    if len(matches) == 1:
        return matches[0]
    if not matches or any("unit" not in m or "symbol" not in m for m in matches):
        return None
    identities = {(m["symbol"], m["value"], m["attrs"].get("Device")) for m in matches}
    units = {m["unit"] for m in matches}
    if len(identities) == 1 and len(units) == len(matches) and 1 in units:
        return next(m for m in matches if m["unit"] == 1)
    return None
