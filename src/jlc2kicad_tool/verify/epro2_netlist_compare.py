# 对照候选和基线 KiCad 工程的独立网表，并用源引脚与导线记录解释差异。
"""Compare two reopened KiCad XML netlists and explain changes against source evidence."""
from __future__ import annotations

from collections import Counter, defaultdict
from hashlib import sha256
from pathlib import Path
import json
import re
from zipfile import ZipFile

from ..kicad.kicad_document import nodes, one, prop, read, value
from ..kicad.net_partitions import compare_net_partitions
from ..project.project_files import design_assets, schematic_files
from ..source.epro2 import Epro2Error
from .epro2_readback import xml_endpoints


def digest(path):
    return sha256(Path(path).read_bytes()).hexdigest()


# 从工程的符号定义提取声明引脚，识别已声明但未出现在 XML 中的引脚。
def declared_pins(project):
    """Include placed library pins absent from the XML node section."""
    result = defaultdict(list)
    for name in schematic_files(project):
        data = read(project / name)
        cache = {s[1]: s for s in nodes(one(data, "lib_symbols") or [], "symbol")}
        for sym in nodes(data, "symbol"):
            ref = prop(sym, "Reference")
            if ref.startswith("#"):
                continue
            unit = value(sym, "unit", 1)
            style = value(sym, "body_style", 1)
            lib_id = value(sym, "lib_name") or value(sym, "lib_id")
            if lib_id not in cache:
                raise Epro2Error(f"placed {ref} has no corresponding local pin inventory ({name}, {lib_id})")
            definitions = cache[lib_id]
            used = list(nodes(definitions, "pin"))
            for sub in nodes(definitions, "symbol"):
                suffix = re.search(r"_(\d+)_(\d+)$", sub[1])
                if suffix is None:
                    raise Epro2Error(f"library {lib_id} has an unknown unit/body-style suffix")
                sub_unit, sub_style = map(int, suffix.groups())
                if sub_unit in (0, unit) and sub_style in (0, style):
                    used.extend(nodes(sub, "pin"))
            for pin in used:
                number = str(value(pin, "number"))
                result[(ref, number)].append({"file": name, "unit": unit, "body_style": style,
                                              "symbol_uuid": value(sym, "uuid"),
                                              "pin_name": value(pin, "name"), "library_id": lib_id})
    return result


def _net_groups(endpoints, keys):
    groups = defaultdict(set)
    for key in keys:
        groups[endpoints[key][0]["net_index"]].add(key)
    return groups


def _what(first, second, unambiguous):
    a = _net_groups(first, unambiguous)
    b = _net_groups(second, unambiguous)
    result = compare_net_partitions([{"pins": v} for v in a.values()], [{"pins": v} for v in b.values()])
    return {tuple(r["pin"]): r for r in result}, a, b


# 读取可用的 V2 源引脚属性，作为对照差异的补充证据。
def _v2_pin_attributes(source, pins):
    """Locate the authored V2 NUMBER row, independently of its target library."""
    with ZipFile(source) as archive:
        def rows(member):
            contents = archive.read(member).decode("utf-8-sig")
            return [(n, json.loads(line)) for n, line in enumerate(contents.splitlines(), 1) if line.strip()]

        devices = json.loads(archive.read("project.json"))["devices"]
        roots = {}
        symbols = {}
        for occurrences in pins.values():
            for data in occurrences:
                page = data["source_member"]
                if page not in roots:
                    attrs = defaultdict(dict)
                    for _, row in rows(page):
                        if row[0] == "ATTR":
                            attrs[row[2]][row[3]] = row[4]
                    roots[page] = defaultdict(list)
                    for parent, values in attrs.items():
                        if values.get("Designator"):
                            roots[page][values["Designator"]].append((parent, values))
                owners = roots[page].get(data["reference"], [])
                if len(owners) != 1:
                    continue
                (component_id, values), = owners
                device = devices.get(values.get("Device"), {}).get("attributes", {})
                symbol_id = values.get("Symbol") or device.get("Symbol")
                if not symbol_id:
                    continue
                member = f"SYMBOL/{symbol_id}.esym"
                if member not in symbols:
                    symbols[member] = {row[2]: (line, row) for line, row in rows(member)
                                       if row[0] == "ATTR" and row[3] in ("NUMBER", "Pin Number")}
                number = symbols[member].get(data["source_pin_record"][1])
                if number is not None:
                    data["authored_pin_number"] = {"member": member, "line": number[0], "record": number[1],
                                                   "component": component_id}


def reference_topology(source, pcb_id):
    # Only the comparison utility reads the historical V2, after conversion.
    from ..conversion.schematic.epro_schematic_scope import inspect_scope
    report = inspect_scope(source, pcb_id)
    groups = {}
    pins = defaultdict(list)
    for i, group in enumerate(report["groups"]):
        ident = ("canonical", group["canonical_net"]) if group["canonical_net"] else ("physical_group", i)
        item = groups.setdefault(repr(ident), {"pins": [], "wires": [], "markers": []})
        item["pins"].extend(group["pins"])
        item["wires"].extend(group["wires"])
        item["markers"].extend(group["markers"])
    for group, data in groups.items():
        for p in data["pins"]:
            pins[p["reference"], p["pin"]].append({"group": group, **p})
    _v2_pin_attributes(source, pins)
    return {"groups": groups, "pins": pins, "diagnostics": report["diagnostics"], "basis": report["basis"]}


def _partition(table, keys, field):
    groups = defaultdict(list)
    for k in sorted(keys):
        rows = table.get(k, ())
        if not rows:
            return None
        partitions = {r.get(field) for r in rows}
        if len(partitions) != 1:
            return None
        groups[next(iter(partitions))].append(k)
    return sorted(sorted(v) for v in groups.values())


def _nets_as_evidence(table, keys):
    group = defaultdict(list)
    names = {}
    for key in sorted(keys):
        n = table[key][0]
        group[n["net_index"]].append(key)
        names[n["net_index"]] = n["net"]
    return [{"name": names[i], "pins": p} for i, p in sorted(group.items())]


# 将相关的同网伙伴变化归并为连接差异，并附上两侧及源端证据。
def _group_changes(change, cgroups, bgroups, candidate, baseline, source3, source_groups, source2):
    targets = set(change)
    groups = []
    while targets:
        expanded = {min(targets)}
        stack = list(expanded)
        while stack:
            pin = stack.pop()
            neighbours = cgroups[candidate[pin][0]["net_index"]] | bgroups[baseline[pin][0]["net_index"]]
            stack.extend(neighbours - expanded)
            expanded.update(neighbours)
        targets.difference_update(expanded)
        ca = _partition(candidate, expanded, "net_index")
        ba = _partition(baseline, expanded, "net_index")
        current = _partition(source3, expanded, "source_group")
        old = _partition(source2["pins"], expanded, "group") if source2 else None
        if current is None:
            result = "EVIDENCE_INSUFFICIENT"
        elif current != ca:
            result = "CANDIDATE_IMPORT_DEFECT"
        elif old == ba and old != current:
            result = "SOURCE_SNAPSHOT_CHANGE"
        elif old == current and ba != current:
            result = "BASELINE_EXISTING_DIFFERENCE"
        else:
            result = "EVIDENCE_INSUFFICIENT_B1_ATTRIBUTION"
        current_g = {r["source_group"] for k in expanded for r in source3.get(k, ())}
        older_g = {r["group"] for k in expanded for r in source2["pins"].get(k, ())} if source2 else set()
        groups.append({"group": len(groups)+1, "classification": result,
                       "effect_vs_b1": "split" if len(ca) > len(ba) else "merge" if len(ca) < len(ba) else "rewire",
                       "affected_pins": sorted(expanded),
                       "candidate_nets": _nets_as_evidence(candidate, expanded),
                       "B1_nets": _nets_as_evidence(baseline, expanded),
                       "source_v3_partition": current, "source_v2_partition": old,
                       "source_v3_records": [r for k in sorted(expanded) for r in source3.get(k, ())],
                       "source_v3_wires_and_labels": {g: source_groups.get(g, []) for g in sorted(current_g)},
                       "source_v2_records": {g: source2["groups"][g] for g in sorted(older_g)} if source2 else {},
                       "verification_if_needed": ("Export the source editor netlist and compare these exact ref/pin endpoints."
                                                  if "INSUFFICIENT" in result else None)})
    return groups


def _endpoint_inventory_groups(entries, older_source):
    groups = []
    by_ref = defaultdict(list)
    for row in entries:
        by_ref[row["ref"]].append(row)
    for ref, parts in sorted(by_ref.items()):
        only_old = [r for r in parts if "ONLY_B1" in r["statuses"]]
        only_new = [r for r in parts if "ONLY_CANDIDATE" in r["statuses"]]
        if not (only_old or only_new):
            continue
        possible = []
        for row in parts:
            current, prior = row["candidate_definition"], row["B1_definition"]
            if len(current) != len(only_old)+1 or len(prior) != 1 or len(current) < 2:
                continue
            if any(len(other["B1_definition"]) != 1
                   or other["B1_definition"][0] != prior[0] for other in only_old):
                continue
            new_xml = row["candidate_xml"]
            old_nodes = [r["B1_xml"] for r in [row, *only_old]]
            if (len(new_xml) != 1 or any(len(n) != 1 or n[0]["net"] != new_xml[0]["net"] for n in old_nodes)
                    or len({s["source_group"] for s in row["source_epro2"]}) != 1):
                continue
            if older_source is None:
                continue
            old_records = [p for pin in (row, *only_old)
                           for p in older_source["pins"].get((ref, pin["pin"]), ())]
            authored = [record["authored_pin_number"]["record"][4] for record in old_records
                        if record.get("authored_pin_number")]
            if (len(old_records) != len(current) or len(authored) != len(old_records)
                    or len({record["group"] for record in old_records}) != 1):
                continue
            old_xy = {(round(r["position"][0], 6), round(-r["position"][1], 6)): r for r in old_records}
            new_xy = {tuple(round(v, 6) for v in r["source_point"]): r for r in row["source_epro2"]}
            if set(old_xy) != set(new_xy) or len(new_xy) != len(current):
                continue
            mapping = [{"position_v3_source_units": p, "v3": new_xy[p], "v2": old_xy[p]}
                       for p in sorted(new_xy)]
            possible.append((row, mapping))
        if not only_new and len(possible) == 1:
            one, mapping = possible[0]
            groups.append({"classification": "SOURCE_EXPORT_PIN_NUMBERING", "reference": ref,
                           "candidate_logical_pin": one["pin"], "shared_network": one["candidate_xml"][0]["net"],
                           "B1_only_pins": [r["pin"] for r in only_old],
                           "position_pairs": mapping, "explanation": "The authored V2 NUMBERs and V3 Pin Numbers differ at identical source positions after reflecting V2 Y. Both snapshots connect all these positions to the same net."})
        else:
            groups.append({"classification": "EVIDENCE_INSUFFICIENT", "reference": ref,
                           "B1_only_pins": [r["pin"] for r in only_old],
                           "candidate_only_pins": [r["pin"] for r in only_new],
                           "minimum_check": "Confirm each affected pin's source ID, number, and membership in the two source exports."})
    return groups


def compare(candidate_xml, baseline_xml, candidate_project, baseline_project, topology, *, older_source=None):
    ce, cc = xml_endpoints(candidate_xml)
    be, bc = xml_endpoints(baseline_xml)
    cd, bd = declared_pins(candidate_project), declared_pins(baseline_project)
    source = defaultdict(list)
    for pin in topology["pins"]:
        source[pin["ref"], pin["pin"]].append(pin)
    # 使用两侧都能唯一对应的端点比较连通分组，并把无位号、无引脚号或有歧义的端点保留在清单中。
    common = {k for k in set(ce) & set(be) if k[0] and k[1] and "?" not in k[0]
              and len(ce[k]) == len(be[k]) == 1 and len(cc[k[0]]) == len(bc[k[0]]) == 1}
    changed, cand_groups, base_groups = _what(ce, be, common)
    all_keys = set(cd) | set(bd) | set(ce) | set(be)
    candidate_export_groups = _net_groups({k: v for k, v in ce.items()}, {k for k, v in ce.items() if len(v) == 1})
    baseline_export_groups = _net_groups({k: v for k, v in be.items()}, {k for k, v in be.items() if len(v) == 1})
    entries = []
    for key in sorted(all_keys):
        ref, pin = key
        c, b = ce.get(key, ()), be.get(key, ())
        cs, bs = cd.get(key, ()), bd.get(key, ())
        reports = []
        if not ref or not pin or "?" in ref:
            reports.append("UNANNOTATED_OR_UNNUMBERED")
        if len(c) > 1 or len(b) > 1 or len(cc.get(ref, ())) > 1 or len(bc.get(ref, ())) > 1:
            reports.append("AMBIGUOUS_XML_KEY")
        if len(cs) > 1 or len(bs) > 1:
            reports.append("MULTIPLE_PHYSICAL_PIN_DEFINITIONS")
        if not (c or cs):
            reports.append("ONLY_B1")
        elif not (b or bs):
            reports.append("ONLY_CANDIDATE")
        elif not c or not b:
            reports.append("DECLARED_BUT_NOT_EXPORTED")
        if any(r["net"].startswith("unconnected-(") or "no_connect" in (r["pintype"] or "")
               for r in [*c, *b]):
            reports.append("UNCONNECTED_OR_NO_CONNECT")
        connecting = key in changed
        renamed = key in common and c[0]["net"] != b[0]["net"]
        if connecting:
            reports.append("CHANGED_CONNECTIVITY")
        if renamed:
            reports.append("NET_NAME_CHANGED")
        one_sided = {}
        if len(c) == 1:
            one_sided["candidate"] = sorted(k for k in candidate_export_groups[c[0]["net_index"]] if k not in bd and k not in be)
        if len(b) == 1:
            one_sided["B1"] = sorted(k for k in baseline_export_groups[b[0]["net_index"]] if k not in cd and k not in ce)
        entries.append({"ref": ref, "pin": pin, "statuses": reports or ["UNCHANGED"],
                        "candidate_xml": c, "B1_xml": b, "candidate_definition": cs, "B1_definition": bs,
                        "source_epro2": source.get(key, []),
                        "other_side_endpoint_missing": {k: v for k, v in one_sided.items() if v},
                        "partition_change": changed.get(key)})
    groups = _group_changes(changed, cand_groups, base_groups, ce, be, source,
                            topology["source_groups"], older_source)
    # 将同网伙伴集合保持一致的网名变化归为纯命名差异。
    name_changes = defaultdict(list)
    for entry in entries:
        if "NET_NAME_CHANGED" in entry["statuses"] and not entry["partition_change"]:
            a, b = entry["candidate_xml"][0]["net"], entry["B1_xml"][0]["net"]
            name_changes[a, b].append((entry["ref"], entry["pin"]))
    return {"summary": {"candidate_xml_endpoints": sum(map(len, ce.values())),
                         "B1_xml_endpoints": sum(map(len, be.values())),
                         "union_declared_or_exported": len(all_keys), "common_unique_xml_endpoints": len(common),
                         "common_without_repeated_definitions": sum(len(cd[k]) <= 1 and len(bd[k]) <= 1 for k in common),
                         "changed_connectivity": len(changed), "connectivity_groups": len(groups),
                         "pin_statuses": dict(Counter(x for row in entries for x in row["statuses"]))},
            "pins": entries, "connection_groups": groups,
            "one_sided_endpoint_groups": _endpoint_inventory_groups(entries, older_source),
            "comparable_partitions": {"candidate": [list(sorted(v)) for v in cand_groups.values()],
                                      "B1": [list(sorted(v)) for v in base_groups.values()]},
            "name_only_groups": [{"candidate": a, "B1": b, "pins": p,
                                  "classification": "PURE_NAMING_CHANGE",
                                  "source_epro2_pins": [x for key in p for x in source[key]],
                                  "source_epro2_wires": {x["source_group"]: topology["source_groups"].get(x["source_group"], [])
                                                        for key in p for x in source[key]}}
                                 for (a, b), p in sorted(name_changes.items())],
            "multiunit": {"candidate": [r for refs in cc.values() for r in refs if len(r["instance_uuids"]) > 1],
                          "B1": [r for refs in bc.values() for r in refs if len(r["instance_uuids"]) > 1]},
            "hashes": {"candidate_xml": digest(candidate_xml), "B1_xml": digest(baseline_xml),
                       "candidate_project": {k: digest(p) for k, p in design_assets(candidate_project).items()},
                       "B1_project": {k: digest(p) for k, p in design_assets(baseline_project).items()}},
            "older_source_diagnostics": older_source["diagnostics"] if older_source else None}
