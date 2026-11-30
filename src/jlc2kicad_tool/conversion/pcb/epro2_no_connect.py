# 把源端明确隔离的 NC 引脚与 KiCad 导出的单引脚网络同步。
"""Represent a source-marked isolated pin with its native KiCad singleton pad net."""
from collections import Counter, defaultdict
import json
from pathlib import Path
from tempfile import NamedTemporaryFile
from xml.etree import ElementTree as ET

import sexpdata

from ...kicad.kicad_document import nodes, one, prop, value, walk
from ..models3d.core import child_spans
from ...project.project_files import save_json


# 要求源引脚、空网络焊盘和 KiCad XML 的单引脚 NC 网络唯一对应。
def plan(topology, objects, xml):
    pins = topology["pins"]
    by_pin = Counter((r["ref"], r["pin"]) for r in pins)
    groups = Counter(r["source_group"] for r in pins)
    bindings = defaultdict(list)
    for r in objects:
        if r.get("target") == "footprint pad net":
            bindings[r["reference"], str(r["number"])].append(r)
    nets = xml.findall("./nets/net")
    names = Counter(n.get("name") for n in nets)
    endpoints = defaultdict(list)
    for net in nets:
        members = net.findall("node")
        for node in members:
            endpoints[node.get("ref"), node.get("pin")].append((net.get("name"), len(members), node))
    rows = []
    for pin in pins:
        if not pin["marked_no_connect"]:
            continue
        key = pin["ref"], pin["pin"]
        markers = pin.get("no_connect_markers", [])
        result = dict(reference=key[0], pin=key[1], markers=markers, status="BLOCKED")
        rows.append(result)
        group = pin["source_group"]
        if (len(markers) != 1 or by_pin[key] != 1 or groups[group] != 1 or pin.get("source_pcb_net")
                or pin.get("source_net") or topology["source_groups"].get(group)):
            result["reason"] = "source pin lacks a unique isolated NO_CONNECT"
            continue
        if len(bindings[key]) != 1:
            result["reason"] = "source PAD_NET missing or ambiguous"
            continue
        pad, = bindings[key]
        if (pad["source_net"] != "" or not pin.get("source_component_identity")
                or pad.get("source_component_identity") != pin["source_component_identity"]):
            result["reason"] = "source pad is assigned or instance identity differs"
            continue
        result.update(uuid=pad["uuid"], pad_net_line=pad["line"])
        if len(endpoints[key]) != 1:
            result["reason"] = "native pin missing or belongs to multiple nets"
            continue
        name, count, node = endpoints[key][0]
        pintype = node.get("pintype", "")
        if (not name or not name.startswith("unconnected-(") or count != 1 or names[name] != 1
                or "no_connect" not in pintype.split("+")):
            result["reason"] = "native XML does not identify a unique no-connect net"
            continue
        result.update(status="CANDIDATE", net=name, pintype=pintype, pinfunction=node.get("pinfunction"))
    return rows


# 仅在选中的焊盘文本范围内写入网络字段，歧义或网名冲突写入诊断。
def bind_board(text, rows, reserved=()):
    """Insert fields into the selected pad spans without reserializing unrelated geometry."""
    selected = {(r["reference"], r["pin"]): r for r in rows if r["status"] == "CANDIDATE"}
    if not selected:
        return text
    uses = Counter()
    pads = defaultdict(list)
    for start, end in child_spans(text):
        block = text[start:end]
        footprint = block.startswith("(footprint ")
        if not footprint and "(net " not in block:
            continue
        expr = sexpdata.loads(block)
        uses.update(n[-1] for n in walk(expr) if len(n) >= 2 and str(n[0]) == "net")
        if footprint:
            ref = prop(expr, "Reference")
            spans = (b for a, b in child_spans(block) if block.startswith("(pad ", a))
            for pad, stop in zip(nodes(expr, "pad"), spans, strict=True):
                key = ref, str(pad[1])
                if key in selected:
                    pads[key].append((pad, start + stop - 1))
    edits = []
    for key, row in selected.items():
        matches = pads[key]
        if len(matches) != 1 or value(matches[0][0], "uuid") != row["uuid"]:
            row.update(status="BLOCKED", reason="target pad missing or ambiguous")
            continue
        pad, end = matches[0]
        fields = [("net", row["net"]), ("pintype", row["pintype"])]
        if row["pinfunction"] is not None:
            fields.append(("pinfunction", row["pinfunction"]))
        present = {field: nodes(pad, field) for field in ("net", "pintype", "pinfunction")}
        same = all(len(present[k]) == 1 and present[k][0][1:] == [v] for k, v in fields)
        if row["pinfunction"] is None and present["pinfunction"]:
            same = False
        if row["net"] in reserved or uses[row["net"]] > int(same):
            row.update(status="BLOCKED", reason="native singleton name already used on the board")
            continue
        if same:
            row["status"] = "BOUND"
            continue
        if any(present.values()):
            row.update(status="BLOCKED", reason="target pad already has electrical fields")
            continue
        line = text.rfind("\n", 0, end) + 1
        indent = text[line:end]
        if indent.strip():
            raise ValueError("unexpected pad closing delimiter in freshly written PCB")
        addition = "".join(f"{indent}\t({field} {sexpdata.dumps(val)})\n" for field, val in fields)
        edits.append((line, addition))
        row["status"] = "BOUND"
    chunks = []
    previous = 0
    for offset, addition in sorted(edits):
        chunks.extend((text[previous:offset], addition))
        previous = offset
    chunks.append(text[previous:])
    return "".join(chunks)


# 取得原生网表、应用可确认的同步项，并输出逐引脚结果。
def synchronize(design, project, topology, runner, repair):
    marked = [p for p in topology["pins"] if p["marked_no_connect"]]
    if not marked:
        return {"status": "NOT_APPLICABLE", "bound": 0, "blocked": 0}
    path = project / "project.kicad_pcb"
    output = project / "no-connect-pads.json"
    native = project / "schematic-audit" / "reopened.xml"
    # The saved-sheet export is reusable only after native netlist equivalence was verified.
    try:
        if not (repair.get("checks", {}).get("native_save_reopen_netlist") and native.is_file()):
            runner.verify_runtime(project)
            native = runner.work.resolve() / "pad-no-connect.xml"
            runner.run(["sch", "export", "netlist", "--format", "kicadxml", "-o", str(native),
                        "project.kicad_sch"], project, "pad-no-connect-netlist")
        xml = ET.parse(native)
    except (OSError, ValueError, RuntimeError, ET.ParseError) as exc:
        rows = [dict(reference=p["ref"], pin=p["pin"], status="BLOCKED", reason=str(exc)) for p in marked]
    else:
        coverage_path = project / "object-coverage.json"
        coverage = json.loads(coverage_path.read_bytes())
        rows = plan(topology, coverage["objects"], xml)
        reserved = {r.identifier[1] for r in design.pcb.records if r.kind == "NET"}
        reserved.update(r["new"] for r in json.loads((project / "net-rename-map.json").read_bytes()))
        old = path.read_text(encoding="utf8")
        new = bind_board(old, rows, reserved)
        if new != old:
            temporary = NamedTemporaryFile(dir=project, mode="w", encoding="utf8", newline="\n", delete=False)
            candidate = Path(temporary.name)
            try:
                with temporary as stream:
                    stream.write(new)
                candidate.replace(path)
            finally:
                candidate.unlink(missing_ok=True)
        bound = {r["uuid"]: r for r in rows if r["status"] == "BOUND"}
        if bound:
            for obj in coverage["objects"]:
                row = bound.get(obj.get("uuid"))
                if row and obj.get("target") == "footprint pad net":
                    obj.update(target_net=row["net"], native_pintype=row["pintype"], no_connect_markers=row["markers"])
            save_json(coverage_path, coverage)
    count = sum(r["status"] == "BOUND" for r in rows)
    status = "COMPLETE" if count == len(rows) else "PARTIAL"
    summary = dict(status=status, bound=count, blocked=len(rows)-count, report=str(output))
    save_json(output, {**summary, "pads": rows})
    return summary
