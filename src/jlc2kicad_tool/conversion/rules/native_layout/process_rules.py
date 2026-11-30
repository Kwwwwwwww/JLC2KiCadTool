"""Retain the KiCad override hierarchy for zone connection and solder openings."""
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
import re


RULE = re.compile(r'^\(rule "([^"\n]+)"\n.*?^\)$', re.M | re.S)
ZONE_TERM = r"B\.Name == '([^'\\*?\[\]\x00-\x1f]+)'"
PAIR_CONDITION = re.compile(
    r"\(A\.Type == 'Pad' && A\.Pad_Type == '(SMD|Through-hole)'\) && "
    r"\(B\.Type == 'Zone' && \((" + ZONE_TERM + r"(?: \|\| " + ZONE_TERM + r")*)\)\)"
)
LAYERS = {"F.Cu":"顶层", "B.Cu":"底层"}


def connection_fields(coverage):
    aliases = coverage.get("graphical_editor", {}).get("rule_names", {})
    fields = defaultdict(list)
    for group in coverage["rules"]:
        if group["type"] not in ("COPPER", "PLANE"):
            continue
        for row in group["fields"]:
            if row.get("status") == "MAPPED" and row.get("constraint") == "zone_connection":
                fields[aliases.get(row["name"], row["name"])].append(row)
    return fields


def read_scope(body):
    match = PAIR_CONDITION.fullmatch(body)
    if match:
        return {(match[1], zone) for zone in re.findall(ZONE_TERM, match[2])}
    return set()


def emit_condition(scope):
    by_zone = defaultdict(set)
    for pad, zone in scope:
        by_zone[zone].add(pad)
    by_types = defaultdict(list)
    for zone, pad_types in by_zone.items():
        by_types[tuple(sorted(pad_types))].append(zone)
    clauses = []
    for pad_types, zones in sorted(by_types.items()):
        types = " || ".join(f"A.Pad_Type == '{t}'" for t in pad_types)
        names = " || ".join(f"B.Name == '{z}'" for z in sorted(zones))
        clauses.append(f"((A.Type == 'Pad' && ({types})) && (B.Type == 'Zone' && ({names})))")
    return " || ".join(clauses)


def compact_connections(text, coverage):
    """Leave every connection rule intact when an unproven rule might compete."""
    fields = connection_fields(coverage)
    by_layer = defaultdict(list)
    all_names = set()
    matched_blocks = 0
    for m in RULE.finditer(text):
        name = m[1]
        if name in all_names:
            return text, {}, [], "规则重名，保留原优先级"
        all_names.add(name)
        lines = [s.strip() for s in m[0].splitlines()[1:-1] if s.strip() and not s.lstrip().startswith("#")]
        if not any(re.search(r"\(constraint\s+zone_connection\b", s) for s in lines):
            continue
        matched_blocks += 1
        layer = next((v[1] for s in lines if (v := re.fullmatch(r'\(layer "([^"]+)"\)', s))), None)
        cond = next((v[1] for s in lines if (v := re.fullmatch(r'\(condition "([^"]+)"\)', s))), None)
        if (len(lines) != 3 or "(constraint zone_connection solid)" not in lines
                or not cond or not layer or not re.fullmatch(r"(F|B|In[1-9]\d*)\.Cu", layer)):
            return text, {}, [], "存在其他连接方式、作用层或约束，保留原优先级"
        actual = read_scope(cond)
        proof = set()
        for row in fields.get(name, []):
            if (row.get("layer") != layer or row.get("source_value") != "DIRECT"
                    or row.get("bounds") != {"style":"solid"} or not read_scope(row.get("condition", ""))):
                return text, {}, [], "源字段、作用层或条件无法逐项对应"
            proof.update(read_scope(row["condition"]))
        if not actual or proof != actual:
            return text, {}, [], "条件或源对象范围无法逐项对应"
        by_layer[layer].append((name, actual))
    if len(re.findall(r'^\s*\(constraint\s+zone_connection\b', text, re.M)) != matched_blocks:
        return text, {}, [], "存在未识别的区域连接语法"
    edits, aliases, entries = {}, {}, []
    for layer, group in by_layer.items():
        scope = set().union(*(s for _,s in group))
        layer_name = LAYERS.get(layer, layer)
        name = f"{layer_name}铺铜直连焊盘"
        if name in all_names and all(old != name for old,_ in group):
            return text, {}, [], "目标名称冲突"
        statement = emit_condition(scope)
        pads = sorted(set(p for p,_ in scope))
        zones = sorted(set(z for _,z in scope))
        label = "、".join({"Through-hole":"通孔", "SMD":"贴片"}[p] for p in pads)
        note = f"{len(zones)} 个指定区域按源定义直连{label}焊盘。"
        block = (f'(rule "{name}"\n  (layer "{layer}")\n  (condition "{statement}")\n'
                 f'  (constraint zone_connection solid)\n  # {note}\n)')
        for index,(old,_) in enumerate(group):
            edits[old] = "" if index else block
            aliases[old] = name
        entries.append({"type":"COPPER / PLANE","entry":"图形规则编辑器 → Custom → "+name,
                        "layer":layer,"name":name,"scope":[{"pad_type":p,"zones":sorted(z for t,z in scope if t==p)} for p in pads],
                        "before":len(group),"after":1,"note":"按层、区域名称及焊盘类型判定。焊盘局部覆盖优先，封装及区域默认值在其后。"})
    return RULE.sub(lambda m:edits.get(m[1],m[0]), text), aliases, entries, None


# Retain only the format fields needed by the audit. Polygons and embedded fonts
# need no decoding; their subtrees are never allocated.
SETUP = {"pad_to_mask_clearance":{}, "pad_to_paste_clearance":{}, "pad_to_paste_clearance_ratio":{},
         "solder_mask_min_width":{}, "tenting":{"front":{}, "back":{}}}
LOCAL = {"solder_mask_margin":{}, "solder_paste_margin":{}, "solder_paste_margin_ratio":{}, "zone_connect":{}}
RESTRICTIONS = {k:{} for k in ("tracks","vias","pads","copperpour","footprints")}
PCB = {"kicad_pcb":{"setup":SETUP, "footprint":{**LOCAL,"pad":LOCAL},
                   "via":{"tenting":SETUP["tenting"]},
                   "zone":{"uuid":{}, "name":{}, "layer":{}, "layers":{}, "keepout":RESTRICTIONS,
                           "connect_pads":{"clearance":{}},"fill":{"thermal_gap":{},"thermal_bridge_width":{}}}}}
TOKEN = re.compile(r'\(|\)|"(?:\\.|[^"\\])*"|[^\s()"]+')


def extract_board(text):
    tokens = iter(m[0] for m in TOKEN.finditer(text))
    root = {"_":[]}
    stack = [(PCB, root)]
    skip = 0
    for token in tokens:
        if skip:
            skip += int(token=="(") - int(token==")")
        elif token == "(":
            name = next(tokens)
            spec, node = stack[-1]
            if name not in spec:
                skip = 1
                continue
            child = {"_":[]}
            node.setdefault(name, []).append(child)
            stack.append((spec[name], child))
        elif token == ")":
            stack.pop()
        else:
            stack[-1][1]["_"].append(token.strip('"'))
    if skip or len(stack) != 1 or len(root.get("kicad_pcb",[])) != 1:
        raise ValueError("板文件结构不完整")
    return root["kicad_pcb"][0]


def scalar(node, key, default=None):
    items = node.get(key, [])
    if items and len(items[0]["_"]) == 1:
        return items[0]["_"][0]
    return default


def physical_entries(folder, coverage):
    board = extract_board((folder / "project.kicad_pcb").read_text(encoding="utf8"))
    setup, = board["setup"]
    fps = board.get("footprint", [])
    pads = [pad for fp in fps for pad in fp.get("pad", [])]
    entries = []
    for kind, global_field, local in (("SOLDER","pad_to_mask_clearance","solder_mask_margin"),
                                      ("PASTE","pad_to_paste_clearance","solder_paste_margin")):
        records = [r for r in coverage["rules"] if r["type"] == kind]
        mapped = [f for r in records for f in r["fields"] if f["status"] == "MAPPED"]
        if not records:
            continue
        row = {"type":kind, "entry":"板设置 → Board Stackup → Solder Mask/Paste",
               "source_fields":[{"field":f["field"],"source_value":f.get("source_value"),"status":f["status"],"reason":f.get("reason")}
                                for r in records for f in r["fields"]],
               "board_mm":scalar(setup, global_field, "0"), "field":global_field,
               "pad_overrides":sum(local in p for p in pads), "footprint_overrides":sum(local in f for f in fps),
               "pad_count":len(pads),"explicit_board_value":global_field in setup,
               "note":"局部开窗在焊盘或封装属性中查看。板级值为 0 时 KiCad 可以省略其序列化字段。"}
        if kind == "SOLDER" and setup.get("tenting"):
            row["tenting"] = {k:scalar(setup["tenting"][0], k) for k in ("front","back")}
            row["via_local_tenting"] = sum("tenting" in via for via in board.get("via",[]))
        if kind == "PASTE":
            row["board_ratio"] = scalar(setup,"pad_to_paste_clearance_ratio","0")
            row["pad_ratio_overrides"] = sum("solder_paste_margin_ratio" in p for p in pads)
        row["mapped_fields"] = [f["field"] for f in mapped]
        entries.append(row)
    zones = {scalar(z,"uuid"):z for z in board.get("zone", []) if scalar(z,"uuid")}
    matched = []
    diagnostics = []
    for p in coverage.get("pours", []):
        if not p.get("target_uuid"):
            continue
        z = zones.get(p["target_uuid"])
        if z is None:
            diagnostics.append({"uuid":p["target_uuid"],"issue":"源映射目标 UUID 未在板文件找到"})
            continue
        con = z.get("connect_pads", [{}])[0]
        fill = z.get("fill", [{}])[0]
        clearance = scalar(con, "clearance")
        matched.append({"name":scalar(z,"name"),"uuid":p["target_uuid"],"layer":scalar(z,"layer",z.get("layers",[{}])[0].get("_")),
                        "clearance_mm":clearance,"matrix":p.get("matrix"),"local_rule":p.get("connection"),
                        "thermal_gap_mm":scalar(fill,"thermal_gap"),"thermal_bridge_mm":scalar(fill,"thermal_bridge_width")})
        expected = p.get("local_clearance_after_mm")
        if expected is not None and (clearance is None or Decimal(clearance) != Decimal(str(expected))):
            diagnostics.append({"uuid":p["target_uuid"],"issue":"板上局部间距与源映射审计值不一致",
                                "board_mm":clearance,"source_mapping_mm":expected})
    entries.append({"type":"COPPER / PLANE", "entry":"PCB 编辑器 → 铺铜区属性",
                    "regions":matched,"board_zones":len(zones),"diagnostics":diagnostics,
                    "note":"表中区域以转换时的 UUID 对应；局部净距与区域填充参数直接取自板文件。"})
    keepouts = []
    for uid, zone in zones.items():
        if zone.get("keepout"):
            flags = zone["keepout"][0]
            layers = zone["layers"][0]["_"] if zone.get("layers") else [scalar(zone,"layer")]
            keepouts.append({"uuid":uid, "layers":layers,"name":scalar(zone,"name"),
                             "objects":{key:scalar(flags,key) for key in RESTRICTIONS}})
    if keepouts:
        entries.append({"type":"规则区","entry":"PCB 编辑器 → 规则区属性","regions":keepouts,
                        "note":"列出板上规则区的有效层及每类对象的禁止或允许标志。"})
    return entries


def apply(folder: Path, coverage: dict) -> dict:
    path = folder / "project.kicad_dru"
    text = path.read_text(encoding="utf8")
    updated, aliases, entries, reason = compact_connections(text, coverage)
    entries.extend(physical_entries(folder, coverage))
    if reason:
        entries.append({"type":"COPPER / PLANE","entry":"保留原规则","reason":reason})
    if updated != text:
        path.write_text(updated,encoding="utf8")
    return {"entries":entries,"aliases":aliases}
