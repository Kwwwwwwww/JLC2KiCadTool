"""Delegate verified, all-layer ordinary TRACK preferences to project net classes."""
from collections import defaultdict
from decimal import Decimal
import re

from .epro2_map import net_scope, rowscope


def apply_track_classes(model, plan, comparison, settings, renames):
    selectors = {s.target: s for s in model.selectors if s.target_type == "NET_CLASS"}
    by_class = defaultdict(list)
    for net in model.nets:
        by_class[net.netType].append(net)
    entries = []
    project = settings["net_settings"]
    defaults = [r for r in model.rules if r.kind == "TRACK" and r.default]
    widths = [r for r in plan.rules if r.get("constraint") == "track_width" and r.get("type") == "TRACK"]
    clean = (comparison is not None and not comparison["blocked"] and len(defaults) == 1
             and [c["name"] for c in project["classes"]] == ["Default"]
             and not project.get("netclass_assignments") and not project.get("netclass_patterns"))
    default_rows = [r for r in widths if defaults and r["source_line"] == defaults[0].line]
    counts = defaultdict(int)
    for name in selectors:
        counts[name.casefold()] += 1

    def preference(rows):
        values = {Decimal(r["bounds"]["opt"]) for r in rows if "opt" in r["bounds"]}
        if len(values) == 1 and all(not r["layer"] and "opt" in r["bounds"] for r in rows):
            return float(values.pop())
        return None

    default_width = preference(default_rows)
    net_names = {renames.get(n.name, n.name) for n in model.nets}
    complements = {"+": "-", "-": "+", "P": "N", "N": "P"}
    net_selectors = {s.target: s for s in model.selectors if s.target_type == "NET" and "TRACK" in s.ruleKeyValue}
    changes = []
    poured = {renames.get(p["net"], p["net"]) for p in plan.pours if p.get("net")}
    for name, selector in sorted(selectors.items()):
        rule = selector.ruleKeyValue.get("TRACK")
        members = sorted(renames.get(n.name, n.name) for n in by_class[name])
        entry = dict(name=name, source_line=selector.line, source_rule=rule, members=members)
        entries.append(entry)
        entry["member_sources"] = []
        for net in sorted(by_class[name], key=lambda n: n.name):
            selected = net_selectors.get(net.name, selector)
            entry["member_sources"].append(dict(source_net=net.name, target_net=renames.get(net.name, net.name),
                                               net_line=net.line, selector_line=selected.line,
                                               selected_track=selected.ruleKeyValue.get("TRACK")))
        if not rule:
            entry.update(status="NOT_APPLICABLE", reason="no explicit class TRACK preference")
            continue
        rows = [r for r in widths if r["source_rule"] == rule]
        entry["hard_rules"] = [r["name"] for r in rows]
        if comparison is None:
            entry.update(status="BLOCKED", reason="source editor or rule model has no verified ordinary TRACK comparator")
            continue
        paired = []
        for member in members:
            match = re.fullmatch(r"(.*)([PN+-])([0-9_]*)", member)
            if match and match[1] + complements[match[2]] + match[3] in net_names:
                paired.append(member)
        if paired:
            entry.update(status="BLOCKED", affected_members=paired,
                         reason="KiCad implicit differential width shadows ordinary netclass track_width")
            continue
        pour_members = sorted(set(members) & poured)
        if pour_members:
            # Native 10.0.6 A/B: assigning a zone net changed track-to-zone clearance violations
            # even with identical DRU and filled polygons. Keep the original scope as a unit.
            entry.update(status="BLOCKED", affected_members=pour_members,
                         reason="netclass assignment on a source pour net has no verified equivalent clearance result")
            continue
        rounded = [r for r in rows if r.get("ordinary_track_comparison")]
        width = preference(rows)
        nominal = [r for r in rows if not r.get("ordinary_track_comparison")]
        member_order = [renames.get(n.name, n.name) for n in sorted(by_class[name], key=lambda n: n.name)]
        expected_scope = (f"({rowscope(0, 'A')} && {net_scope(member_order, 'A')})"
                          if clean and rounded and set(members) == set(rounded[0]["ordinary_track_comparison"]["target_nets"])
                          else None)
        if not (clean and default_width is not None and width is not None and members
                and rule != defaults[0].name and name.casefold() != "default" and counts[name.casefold()] == 1
                and not any(n.differentialName for n in by_class[name]) and len(rounded) == 1
                and set(rounded[0]["ordinary_track_comparison"]["target_nets"]) == set(members)
                and all(r["condition"] == expected_scope for r in nominal)):
            entry.update(status="BLOCKED", reason="unique all-layer ordinary class scope and routing preference not established")
            continue
        changes.append((entry, rows, width))
    if changes:
        project["classes"][0]["track_width"] = default_width
        delegated = sorted(n for entry, _, _ in changes for n in entry["members"])
        for row in default_rows:
            if not row.get("ordinary_track_comparison"):
                # Class-specific all-layer rules cover these members; keep the original fallback for every other net.
                row["condition"] = f"({row['condition']}) && !{net_scope(delegated, 'A')}"
        assignments = project.setdefault("netclass_assignments", {})
        for entry, rows, width in changes:
            name = entry["name"]
            project["classes"].append(dict(name=name, priority=0, track_width=width))
            assignments.update({n: [name] for n in entry["members"]})
            entry.update(status="MAPPED", field=f"net_settings.classes.{name}.track_width", mm=width,
                         hard_rules=[r["name"] for r in rows])
            for row in rows:
                row["bounds"].pop("opt")
    return entries
