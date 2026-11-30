"""Distribute the writer's resolved constraints while retaining their source coverage."""
from collections import Counter
from decimal import Decimal
import json
from pathlib import Path
import re

from ..epro2_gui import _comment
from .rule_blocks import compact_matrix, parse, remap, source_rows
from .via_preferences import separate_preferences


OBJECTS = {"Track":"走线","SMD pad":"贴片焊盘","PTH pad":"通孔焊盘","SMD testpoint":"贴片测试点",
           "PTH testpoint":"通孔测试点","Via":"过孔","FILL / teardrop":"填充或泪滴","Pour / plane":"铺铜",
           "Slot region":"槽区","Copper line graphic":"铜线图形","Text / image":"文本或图像","Board edge":"板边","Drill":"钻孔"}
FAMILIES = {"SAFE":"电气间距矩阵","TRACK":"常规线宽","RADIUS":"过孔外径与孔径","OTHER":"其他间距",
            "DIFFER_ENTAIL":"差分布线","NET_LENGTH":"网络长度","NET_LENGTH_TOLERANCE":"等长组容差",
            "SOLDER":"阻焊开窗","PASTE":"锡膏开窗","COPPER":"铺铜连接","PLANE":"内电层",
            "BLIND":"盲埋孔","AUTO_ROUTER":"自动布线偏好"}
FIELDS={"min_clearance":"最小铜净距","min_track_width":"最小线宽","min_hole_clearance":"铜到孔的最小距离",
        "min_copper_edge_clearance":"铜到板边的最小距离","min_hole_to_hole":"孔到孔的最小距离",
        "min_via_diameter":"最小过孔外径","min_via_annular_width":"最小环宽",
        "min_through_hole_diameter":"最小通孔钻径","min_silk_clearance":"最小丝印间距",
        "min_text_height":"最小文字高度","min_text_thickness":"最小文字笔画宽度",
        "track_width":"普通线宽","diff_pair_width":"差分线宽","diff_pair_gap":"差分间隙",
        "via_diameter":"过孔外径","via_drill":"过孔钻径","clearance":"铜净距",
        "pad_to_mask_clearance":"阻焊扩展","pad_to_paste_clearance":"锡膏扩展"}
PANEL = {"clearance":"Electrical → Clearance → Minimum clearance",
         "edge_clearance":"Electrical → Clearance → Copper to edge clearance",
         "hole_clearance":"Electrical → Copper to hole clearance",
         "hole_to_hole":"Manufacturability → Hole → Hole to hole distance",
         "via_diameter":"Manufacturability → Hole → Via style","diff_pair_gap":"Highspeed design → Routing diff pair",
         "length":"Highspeed design → Absolute length","skew":"Highspeed design → Matched length diff pair",
         "track_width":"Highspeed design → Routing width","zone_connection":"Custom → Custom rule",
         "annular_width":"Manufacturability → Minimum annular width",
         "min_resolved_spokes":"Electrical → Minimum thermal relief spoke count"}


def layer_name(layer):
    if layer is None: return "全部适用层"
    return {"F.Cu":"顶层","B.Cu":"底层"}.get(layer,layer)


def metadata(block, rows, pair_names):
    kinds = block.kinds
    panel = PANEL.get(kinds[0],"Custom → Custom rule") if kinds else "Custom → Custom rule"
    if not rows:
        return block.name, "详见原规则定义。", panel
    first = rows[0]
    family = first["type"]
    bounds = first["bounds"]
    if family == "COPPER" and kinds == ("zone_connection", "thermal_spoke_width", "thermal_relief_gap"):
        connection = next(r for r in rows if r["constraint"] == "zone_connection")
        pad = {"mulPad": "通孔焊盘", "sglPad": "贴片焊盘"}[connection["field"].partition(".")[0]]
        return (f"{connection['source_scope']} {layer_name(connection['layer'])}{pad}热焊盘连接",
                "在同一作用条件下编辑连接方式、辐条宽度和气隙。", panel)
    if first.get('source_footprint_region'):
        return ('封装固定铜禁入', '检查封装原始禁区内的源固定铜。走线和封装由区域属性检查，铺铜使用独立避让区。', panel)
    if first.get('source_thermal_spoke_floor'):
        return (layer_name(first['layer'])+'热焊盘有效辐条',
                '跟随源热焊盘连接条件；数量为目标兼容设置，源文件没有独立数量下限。网络断连仍单独检查。', panel)
    if first.get('rect_slot_geometry_guard'):
        return ('矩形槽边界一致性', '槽边界或笔画变更后需重新生成源区域映射；此项防止沿用过时的整体归属。', panel)
    if first.get('rect_slot_mapping'):
        info=first['rect_slot_mapping']
        if info['independent_drill_check']:
            return ('矩形槽与贯通过孔钻孔净距',
                    '独立检查实际钻孔；数值已按原槽线的半笔画折算，源值及区域见覆盖报告。',panel)
        return '矩形槽与贯通过孔铜净距','按整个源槽及过孔中心选择区域；钻孔另行检查。',panel
    if first.get('pad_edge_mapping'):
        info=first['pad_edge_mapping']
        if info.get('all_copper_edge_band'):
            return ('区域通孔焊盘板边禁布',
                    '按焊盘中心选择源区域，在全部铜层检查铜边距；大间距用等价禁布带表示，修改距离需重新生成该参考区。',panel)
        edge='圆槽' if info['source_cell'][0]==8 or info['source_cell'][1]==8 else '主板边'
        if info['independent_drill_check']:
            return (edge+'到通孔钻孔净距',
                    '独立检查实际钻孔，孔径或偏移修改后仍生效；原版无专属数值面板，保留于 Custom。',panel)
        return edge+'到通孔焊盘铜净距','检查焊盘铜边缘；钻孔由独立规则检查。',panel
    if first.get('source_refill_drc_difference'):
        return ('区域铺铜填充间距',
                '源端填充与专用铜 DRC 使用不同参数；目标按填充值重铺并检查，对照报告保留两个源值及此限制。',panel)
    if first.get('via_slot_coupling'):
        info=first['via_slot_coupling']
        return (f"圆槽与贯通过孔合成净距 · 尺寸组{info['size_class']}",
                "同时保持源铜到槽和孔到槽要求；此数值是合成约束。对应外径、孔径及适用区域见条件；改变尺寸后须重新核实映射。",panel)
    if first.get('slot_region'):
        types=[('固定铜皮' if t=='FILL / teardrop' else OBJECTS.get(t,t)) for t in first.get('source_types',())]
        return ('与'.join(types), '源槽区间距；对象、层和规则区域见条件，未分类对象保持原约束。',panel)
    if first.get("via_land_pair"):
        return (layer_name(first["layer"])+"两过孔均无焊环",
                "只适用于本层双方都没有源焊环的过孔；孔到孔距离仍由源 OTHER 规则检查。",panel)
    if first.get("edge_band"):
        objects="、".join(OBJECTS.get(t,t) for t in first.get("source_types",()) if t!="Board edge")
        return "区域板边禁布 · "+(objects or "铜对象"), "由源区域板边规则生成，生效区域和对象见条件。", panel
    if kinds==("skew",) and "(within_diff_pairs)" not in block.text and not re.search(
            r'\(condition ".*(?:NetName|isCoupledDiffPair)',block.text):
        panel = "Highspeed design（见实际面板）"
    if kinds==("track_width",) and "(opt " in block.text and len(bounds)==3:
        lo, opt, hi = [Decimal(bounds[k]) for k in ("min","opt","max")]
        if opt-lo != hi-opt: panel = "Custom → Custom rule"
    if family == "DIFFER_ENTAIL" and kinds in (("diff_pair_gap",), ("clearance",)):
        condition = first.get("condition") or ""
        members = frozenset(re.findall(r"[AB]\.NetName == '([^']+)'", condition))
        if members in pair_names and "AB.isCoupledDiffPair()" in condition:
            label = "耦合段间隙" if kinds == ("diff_pair_gap",) else "差分对内铜净距"
            return f"{pair_names[members]} {label}", "仅作用于条件所选的差分对。", panel
    if family=="DIFFER_ENTAIL" and kinds==("skew",) and "max" in bounds:
        members=frozenset(re.findall(r"A\.NetName == '([^']+)'",first.get("condition") or ""))
        if members in pair_names:
            return (pair_names[members]+" 差分长度差",
                    "仅比较 "+" 和 ".join(sorted(members))+"。"+
                    ("按源端累加走线长度，不计过孔高度；内部焊盘长度已核实为零。" if first.get("source_length_model") else ""),panel)
    if family=="DIFFER_ENTAIL" and kinds==("track_width",) and block.name.startswith("Track width "):
        members=frozenset(re.findall(r"A\.NetName == '([^']+)'",first.get("condition") or ""))
        label=pair_names.get(members,first["source_rule"])
        return f"{label} {layer_name(first['layer'])}差分线宽","适用网络和层见条件，允许范围及推荐宽度见约束字段。",panel
    # Names created by a type-specific pass already describe their scope.
    if not block.name.isascii():
        short = next((s.strip()[1:].strip() for s in block.text.splitlines() if s.strip().startswith("#")), "")
        return block.name, short, panel
    if family=="SAFE":
        combos = list(dict.fromkeys(tuple(OBJECTS.get(t,t) for t in r.get("source_types",())) for r in rows))
        layer=layer_name(first["layer"])
        zones=sorted({r.get("source_scope") for r in rows if r.get("source_scope")})
        kind=first["constraint"]
        if len(combos)==1:
            pair=combos[0]
            title=("与".join(pair) if len(set(pair))>1 else pair[0]+"之间") if pair else "铜净距"
        elif kind=="edge_clearance": title="铜到板边"
        elif kind=="hole_clearance": title="铜到钻孔"
        elif all("铺铜" in c for c in combos): title="铺铜净距"
        else: title="铜净距"
        zone_prefix = (layer+"指定区域 " if first["layer"] else "默认铺铜 ") if zones else (layer+" " if first["layer"] else "")
        count=f"{len(combos)} 种对象组合" if len(combos)>1 else "、".join(combos[0]) if combos else "源矩阵"
        note=f"{layer}，{count}。"
        if zones:note += " 适用区域："+"、".join(zones[:4])+(" 等。" if len(zones)>4 else "。")
        return zone_prefix+title+(f"（{len(combos)} 种组合）" if len(combos)>1 else ""), note, panel
    if family=="TRACK":
        if first.get("ordinary_track_comparison"):
            return layer_name(first["layer"])+"普通走线宽度（取整检查）","适用于源规则所选普通网络的走线与圆弧。",panel
        return layer_name(first["layer"])+"走线宽度", "线宽允许范围与推荐值见约束字段。", panel
    if family=="RADIUS":
        if kinds == ("annular_width",):
            if first.get("source_pth_annulus"):
                return "通孔焊盘最小孔环","源端未设正孔环下限；可在此另设目标要求。过孔沿用各自约束。",panel
            return "贯通过孔最小孔环","仅适用于普通贯通过孔，焊盘和其他过孔沿用各自约束。",panel
        title="贯通过孔" if "== 'Through'" in (first.get("condition") or "") else "其他过孔"
        return title+"尺寸","设置过孔外径和钻孔的允许范围。",panel
    if family=="OTHER" and "min" in bounds:
        return "孔到孔最小间距","检查两个钻孔边缘之间的最小距离。",panel
    return block.name,FAMILIES.get(family,family)+"，源定义见规则覆盖文件。",panel


def rule_section(sources, kinds, pours):
    families = {r["type"] for r in sources}
    if families == {"DIFFER_ENTAIL"}:
        return "差分布线"
    if any(r.get("source_thermal_spoke_floor") for r in sources):
        return "热焊盘有效辐条"
    scopes = {r["source_scope"] for r in sources if r.get("source_scope")}
    if len(scopes) == 1 and scopes <= pours:
        return "铺铜 · " + next(iter(scopes))
    if families == {"SAFE"}:
        return "电气间距与板边"
    if families in ({"COPPER"}, {"PLANE"}):
        return "铺铜连接"
    if (families and families <= {"RADIUS", "TRACK", "OTHER"}) or kinds == ("via_diameter", "hole_size"):
        return "走线、过孔与钻孔"
    return FAMILIES.get(next(iter(families)), "其他约束") if len(families) == 1 else "其他约束"


_METRIC_CLAUSE = re.compile(r"  \(constraint \w+(?: \((?:min|opt|max) -?\d+(?:\.\d+)?mm\))+\)\n?")
_MM_DECIMAL = re.compile(r"(-?\d+\.\d+)mm")


def short_dimensions(line):
    if _METRIC_CLAUSE.fullmatch(line):
        return _MM_DECIMAL.sub(lambda m: m[1].rstrip("0").rstrip(".") + "mm", line)
    return line


def write_json(path, value):
    path.write_text(json.dumps(value,ensure_ascii=False,indent=2)+"\n",encoding="utf8")


def cell(v):
    return str(v).replace("\n"," ").replace("|","\\|")


def guide(folder, coverage, audit):
    lines=["# 设计规则入口", "", "在 PCB 编辑器的板设置中查看板级约束、网络类和阻焊/锡膏参数。在画布上选择铺铜区、焊盘或规则区可查看该对象的属性。", "",
           "| 入口 | 本工程的设置 |","|---|---|"]
    native_rows={}
    for r in audit["native_entries"]:
        if ("rule" in r and "pair" in r) or ("scope" in r and "before" in r):
            continue
        if "delegated" in r and not r["delegated"]:
            continue
        if "mm" in r:
            key=r.get("field","").split(".")[-1]
            value=f"{FIELDS.get(key,key)} {r['mm']} mm"
        elif "board_mm" in r:
            value=f"{FIELDS.get(r['field'],r['field'])} {r['board_mm']} mm，{r['pad_overrides']} 个焊盘、{r['footprint_overrides']} 个封装有局部覆盖"
            if r.get("tenting")=={"front":"yes","back":"yes"}: value += "，过孔双面盖油"
        elif r.get("type")=="规则区" and "regions" in r:
            value=f"{len(r['regions'])} 个规则区，作用层和禁止对象见下表"
        elif "regions" in r:
            value=(f"{len(r['regions'])} 个绑定区域，逐区净距见下表" if r["regions"] else "本工程没有已绑定的普通铺铜区")
        else:
            value=r.get("note") or r.get("reason") or r.get("source") or r.get("type") or r.get("field") or ""
        entry=r.get("entry","图形规则编辑器")
        native_rows.setdefault(entry,[])
        if value not in native_rows[entry]:
            native_rows[entry].append(value)
    for entry,values in native_rows.items():
        lines.append(f"| {cell(entry)} | {cell(' / '.join(values))} |")
    for r in audit["native_entries"]:
        if not r.get("regions"):continue
        if r.get("type")=="规则区":
            lines += ["","## 规则区属性","","| 源对象 | 作用层 | 禁止对象 |","|---|---|---|"]
            names={"copperpour":"铺铜","vias":"过孔","tracks":"走线","pads":"焊盘","footprints":"封装"}
            records={row.get("uuid"):row for row in r.get("source_objects",[])}
            for region in r["regions"]:
                mapped=records.get(region["uuid"],{})
                blocked="、".join(names.get(k,k) for k,v in region["objects"].items() if v=="not_allowed")
                lines.append(f"| {cell(mapped.get('record') or region.get('name') or region['uuid'])} | {cell('、'.join(region['layers']))} | {cell(blocked)} |")
            continue
        lines += ["", "## 铺铜区属性", "", "| 区域 | 层 | 局部净距 mm | 间距规则 | 连接规则 |","|---|---|---:|---|---|"]
        for z in r["regions"]:
            lines.append("| "+" | ".join(cell(z.get(k,"")) for k in ("name","layer","clearance_mm","matrix","local_rule"))+" |")
    lines += ["","## 图形规则编辑器","","| 分类 | 可搜索的规则名 | 说明 |","|---|---|---|"]
    for n, r in sorted(audit["rules"].items(),key=lambda i:(i[1]["entry"],i[0])):
        lines.append(f"| {cell(r['entry'])} | {cell(n)} | {cell(r['note'])} |")
    lines += ["","## 源定义与缺口","","| 源规则族 | 源定义数 | 字段记录状态 |","|---|---:|---|"]
    for fam in sorted({r["type"] for r in coverage["rules"]}):
        rec=[r for r in coverage["rules"] if r["type"]==fam]
        counts=Counter(f["status"] for r in rec for f in (r["fields"] or [r]))
        lines.append(f"| {cell(FAMILIES.get(fam,fam))}（{cell(fam)}） | {len(rec)} | {cell(dict(counts))} |")
    if audit["diagnostics"]:
        lines.extend(["","## 适配说明",""]+[f"- {cell(v)}" for v in audit["diagnostics"]])
    lines += ["","[嘉立创原始矩阵和逐字段映射](rule-coverage.md) · [原始数值、选择器和诊断](rule-coverage.json) · [规则标题、原生入口和作用域反查](规则入口.json)"]
    (folder/"规则入口.md").write_text("\n".join(lines)+"\n",encoding="utf8")


def save_index(folder,coverage,audit):
    preserved=[]
    area_sources=[]
    area_entry=None
    for entry in audit["native_entries"]:
        if entry.get("type")=="规则区":
            area_sources.extend(entry.get("objects",[]))
            if "regions" in entry:
                area_entry=entry
            elif entry.get("objects"):
                continue
        preserved.append(entry)
    if area_entry is not None and area_sources:
        area_entry["source_objects"]=area_sources
    elif area_sources:
        preserved.append({"type":"规则区","entry":"PCB 编辑器 → 规则区属性","source_objects":area_sources,
                          "note":f"已生成 {len(area_sources)} 个规则区映射，源信息见规则入口 JSON。"})
    audit["native_entries"]=preserved
    write_json(folder/"规则入口.json",audit)
    guide(folder,coverage,audit)


def apply(folder: Path, coverage: dict, *, shadow=None):
    from jlc2kicad_tool.conversion.rules.epro2_emit import write_coverage
    from .differential import apply as apply_diff
    from .native_defaults import apply as apply_defaults
    from .process_rules import apply as apply_process
    gui=coverage.get("graphical_editor")
    audit={"schema":"kicad-native-rule-layout/v1","native_entries":[],"rules":{},"diagnostics":[],
           "baseline_names":{},"reference_titles":[]}
    path=folder/"project.kicad_dru"
    if gui and path.is_file():
        head,blocks=parse(path.read_text(encoding="utf8"))
        initial={b.name:b.name for b in blocks if b.kinds}
        refs=[b for b in blocks if not b.kinds and b.name.startswith("INFO ") and b.string("condition")=="1 == 0"]
        audit["reference_titles"]=[b.name for b in refs]
        audit["source_notes"]={b.name:[line.strip()[1:].lstrip() for line in b.text.splitlines() if line.lstrip().startswith("#")] for b in refs}
        blocks=[b for b in blocks if b not in refs]
        blocks,changes=compact_matrix(blocks,coverage)
        def adjust(changes):
            remap(coverage,changes)
            for orig, now in initial.items(): initial[orig]=changes.get(now,now)
        adjust(changes)
        if shadow is not None:
            shadow.layout_edits(changes, "compact_matrix")
        path.write_text(head+"".join(b.text for b in blocks),encoding="utf8")
        for change in (apply_diff,apply_defaults,apply_process):
            result=change(folder,coverage)
            audit["native_entries"].extend(result["entries"])
            audit["diagnostics"].extend(result.get("diagnostics",[]))
            adjust(result["aliases"])
            if shadow is not None:
                shadow.layout_edits(result["aliases"], change.__module__)
        head,blocks=parse(path.read_text(encoding="utf8"))
        rows=source_rows(coverage)
        final_blocks=[]
        for original in blocks:
            result=separate_preferences(original, rows[original.name])
            if result:
                targets, bounds=result
                final_blocks.extend(((targets,original.name,"opt"),(bounds,original.name,"range")))
            else:
                if set(original.kinds)=={"via_diameter","hole_size"} and "(opt " in original.text:
                    audit["diagnostics"].append(f"{original.name}：作用域或数值组合未经验证，已保留源规则。请在自定义规则文本中编辑。")
                final_blocks.append((original,original.name,None))
        blocks=[b for b,_,_ in final_blocks]
        taken=set()
        renames={}
        pairs={}
        for item in json.loads((folder/"net-rename-map.json").read_bytes()):
            if item.get("source_pair"):
                pairs.setdefault(item["source_pair"],set()).add(item["new"])
        pair_names={frozenset(v):k for k,v in pairs.items() if len(v)==2}
        pours = {p.get("pour_name") for p in coverage.get("pours", [])}
        previous_section = None
        seen_notes = set()
        shadow_edits = []
        for b,original,role in final_blocks:
            sources=rows[original]
            if role=="opt":
                title=b.name
                note="外径和钻孔的推荐值见文本规则的两个 opt 字段。允许范围在同组的尺寸规则中编辑。"
                entry="PCB 板设置 → 自定义规则文本（布线推荐值）"
            else:
                title,note,entry=metadata(b,sources,pair_names)
                if role=="range":
                    note+=" 外径和钻孔的推荐值保存在同组的布线推荐值规则。"
            if title in taken:
                origin=", ".join(sorted({r["source_rule"] for r in sources}))
                title=f"{title} · {origin or b.name}"
            title=" ".join(title.splitlines()).replace('"','＂').replace(chr(92),'＼')
            base=title
            i=2
            while title in taken:
                title=f"{base} ({i})"
                i+=1
            taken.add(title)
            if shadow is not None:
                shadow_edits.append((original, title, role))
            if role!="opt":
                renames[original]=title
            chunks=b.text.splitlines(keepends=True)
            chunks[0]=f'(rule "{title}"\n'
            chunks = [short_dimensions(line) for line in chunks if not line.lstrip().startswith("#")]
            section = rule_section(sources, b.kinds, pours)
            if section != previous_section:
                chunks.insert(0, _comment(section).lstrip() + "\n")
                previous_section = section
                seen_notes.clear()
            if note and note not in seen_notes:
                end = next(i for i in reversed(range(len(chunks))) if chunks[i].rstrip() == ")")
                chunks.insert(end, _comment(note) + "\n")
                seen_notes.add(note)
            b.text = "".join(chunks)
            audit["rules"][title]={"entry":entry,"note":note,"sources":list(dict.fromkeys(r["name"] for r in sources))}
            if role=="opt":
                audit["rules"][title]["source_bounds"]=["opt"]
            elif role=="range":
                audit["rules"][title]["source_bounds"]=["min","max"]
        adjust(renames)
        if shadow is not None:
            shadow.finish_layout(shadow_edits)
        audit["baseline_names"]=initial
        path.write_text(head+"".join(b.text for b in blocks),encoding="utf8")
        gui["active_rules"]=sum(bool(b.kinds) for b in blocks)
        gui["reference_entries"]=0
        if sum(b.kinds==() for b in blocks):
            audit["diagnostics"].append("非转换器资料的无约束规则保留原定义。")
    else:
        audit["diagnostics"].append("当前设计没有可用的图形规则计划。详见源规则覆盖和转换器诊断。")
    obj=json.loads((folder/"object-coverage.json").read_bytes())
    areas=[r for r in obj["objects"] if r.get("target")=="keepout rule area"]
    if areas:
        audit["native_entries"].append({"type":"规则区","entry":"PCB 编辑器 → 规则区属性",
                                       "note":f"{len(areas)} 个源对象映射为规则区。","objects":areas})
    for item in coverage.get("track_classes", []):
        source_names = set(item.get("hard_rules", ()))
        item["target_rules"] = [title for title, row in audit["rules"].items()
                                if source_names.intersection(row["sources"])]
        if item["status"] == "BLOCKED":
            audit["diagnostics"].append(f"{item['name']}：保留现有 TRACK 规则。{item['reason']} "
                                        + ", ".join(item.get("affected_members", ())))
        if item["status"] == "MAPPED":
            audit["native_entries"].append({**item, "entry": "板设置 → Net Classes → " + item["name"],
                                            "source": item["source_rule"], "nets": item["members"]})
    coverage["native_layout"]={"index":"规则入口.md","trace":"规则入口.json",
                               "reference_records_in_source_notes":len(audit["reference_titles"])}
    write_coverage(folder,coverage)
    save_index(folder,coverage,audit)
