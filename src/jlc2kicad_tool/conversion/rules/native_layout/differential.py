"""Distribute a uniform, explicitly selected differential family across native entries."""
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from itertools import product
import json
from pathlib import Path
import re

from .rule_blocks import Block, parse, source_rows


CLASS_NAME = "差分布线"
TRACK = "(A.Type == 'Track' && A.Width > 0mm)"
TITLES = {"track_width": "差分线宽界限", "diff_pair_gap": "差分耦合段最小间隙",
          "clearance": "差分对内最小铜净距"}
ENTRIES = {"track_width": "Highspeed design → Routing width",
           "diff_pair_gap": "Highspeed design → Routing diff pair",
           "clearance": "Electrical → Clearance → Minimum clearance"}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def group_or(conditions):
    return "(" + " || ".join("(" + c + ")" for c in dict.fromkeys(conditions)) + ")"


def select_pairs(folder, coverage, selectors):
    require(not coverage.get("scoped_application") and not coverage.get("schema_diagnostics"),
            "区域选择或源格式涉及额外条件")
    for selector in coverage["selectors"]:
        require(selector["target_type"] in {"NET", "DIFF_PAIR"} and not selector.get("ruleKeyValue"),
                "存在额外的规则选择或规则优先级")
    names = {s["target"] for s in selectors}
    require(len(names) == len(selectors), "差分对被重复选择")
    rows = json.loads((folder/"net-rename-map.json").read_bytes())
    pairs = defaultdict(dict)
    members = set()
    for row in rows:
        if row.get("kind") == "literal_slash":
            continue
        pair, pol, net = row["source_pair"], row["polarity"], row["new"]
        require(pair in names and pol in ("P", "N") and pol not in pairs[pair]
                and net not in members and re.fullmatch(r"[A-Za-z0-9_$-]+", net)
                and net.endswith("_" + pol), "差分成员缺失、重复或无法按原样分配")
        pairs[pair][pol] = net
        members.add(net)
    require(set(pairs) == names and all(set(p) == {"P", "N"} and p["P"][:-2] == p["N"][:-2]
            for p in pairs.values()), "源选择器与 KiCad 成对网络不一致")
    return pairs


def conditions(n, p):
    # Compare with the generator's exact predicates. More complex selectors require a new proof.
    net = f"(A.NetName == '{n}' || A.NetName == '{p}')"
    pair = (f"(((A.NetName == '{n}') && (B.NetName == '{p}')) || "
            f"((B.NetName == '{n}') && (A.NetName == '{p}')))")
    coupled = "AB.isCoupledDiffPair() && "
    return {"track_width": TRACK + " && " + net, "skew": net,
            "diff_pair_gap": coupled + pair,
            "clearance": coupled + TRACK + " && " + TRACK.replace("A.", "B.") + " && " + pair}


def classify(blocks, coverage, pairs):
    by_title = source_rows(coverage)
    pair_nets = {net.casefold() for members in pairs.values() for net in members.values()}
    patterns = { (kind, cond): pair for pair, nets in pairs.items()
                 for order in [(nets["N"], nets["P"]), (nets["P"], nets["N"])]
                 for kind, cond in conditions(*order).items()}
    families = defaultdict(dict)
    scalar = []
    definitions = set()
    for i, b in enumerate(blocks):
        rows = by_title.get(b.name, [])
        diff = [r for r in rows if r["type"] == "DIFFER_ENTAIL"]
        if not diff:
            if "track_width" in b.kinds:
                if len(rows)==1 and rows[0].get("ordinary_track_comparison"):
                    from jlc2kicad_tool.conversion.rules.epro2_map import net_scope
                    r=rows[0]
                    nets=r["ordinary_track_comparison"].get("target_nets")
                    require(isinstance(nets,(tuple,list)) and nets and all(isinstance(n,str) and n for n in nets)
                            and not pair_nets.intersection(n.casefold() for n in nets)
                            and not any(any(c in n for c in "*?[]") for n in nets)
                            and r["type"]=="TRACK" and b.kinds==("track_width",)
                            and b.string("condition")==r["condition"]==TRACK+" && "+net_scope(nets,"A")
                            and r.get("layer")==b.string("layer"), "普通走线取整与差分成员或作用域重叠")
                    continue
                require(len(rows)==1 and rows[0]["type"]=="TRACK" and b.kinds==("track_width",)
                        and b.string("condition")==rows[0]["condition"]==TRACK
                        and rows[0]["layer"]==b.string("layer"), "存在其他走线宽度作用域")
                scalar.append((i,b))
            continue
        require(len(rows)==1 and len(b.kinds)==1, "差分与其他约束混合")
        r, = rows
        kind, = b.kinds
        layer = b.string("layer")
        cond = b.string("condition")
        pair = patterns.get((kind, cond))
        require(pair is not None and kind==r["constraint"] and cond==r["condition"] and layer==r.get("layer"),
                "差分约束或网络条件与源证据不一致")
        if kind=="skew":
            require(r["field"]=="differPairLenTolerMax" and layer is None, "未知长度差作用域")
        else:
            fields = {"track_width":r"stroWidth\.content\[layerId=\d+\]",
                      "diff_pair_gap":r"spacing\.content\[layerId=\d+\]",
                      "clearance":r"spacing\.content\[layerId=\d+\]\.spacMin"}
            require(re.fullmatch(fields[kind], r["field"]) and layer is not None and
                    re.fullmatch(r"(?:F|B|In[1-9]\d*)\.Cu",layer), "未知差分字段或铜层")
        bounds = r["bounds"]
        slots = {"track_width":("min","opt","max"),"diff_pair_gap":("min","opt"),
                 "clearance":("min",),"skew":("max",)}[kind]
        require(set(bounds)==set(slots), "差分界限不全或有额外界限")
        values = [Decimal(str(bounds[k])) for k in slots]
        require(all(v.is_finite() and v>=0 for v in values) and values==sorted(values),
                "差分界限值无效")
        clause = kind + " " + " ".join(f"({k} {bounds[k]}mm)" for k in slots)
        code = [s.strip() for s in b.text.rstrip().splitlines()[1:-1] if s.strip() and not s.lstrip().startswith("#")]
        expected = [f'(condition "{cond}")', f"(constraint {clause})"]
        if layer:
            expected.append(f'(layer "{layer}")')
        require(sorted(code)==sorted(expected), "含有额外的层、严重度或约束属性")
        key = (pair,layer)
        require(key not in families[kind], "同一差分对和层有重复界限")
        families[kind][key] = (i,b,r,clause)
        definitions.add((r["source_line"],r["source_rule"]))
    require(set(families)==set(TITLES)|{"skew"} and len(definitions)==1,
            "需要单一源定义及完整的宽度、间隙、净距、长度差")
    layers = {layer for _,layer in families["track_width"]}
    require(set(families["skew"])==set(product(pairs,[None])), "长度差未逐对绑定")
    for kind in TITLES:
        rows = families[kind]
        require(set(rows)==set(product(pairs,layers)) and len({v[3] for v in rows.values()})==1,
                "层、成员或数值不相同")
        ids = {row[0] for row in rows.values()}
        require(all(i in ids or kind not in blocks[i].kinds for i in range(min(ids),max(ids)+1)),
                "合并将跨过其他同类约束")
    width_ids = [v[0] for v in families["track_width"].values()]
    require({b.string("layer") for _,b in scalar} == layers
            and len(scalar)==len(layers) and all(i<min(width_ids) for i,_ in scalar),
            "常规线宽与差分的优先级或作用层无法等价")
    return families, scalar, layers


def apply(folder:Path, coverage:dict)->dict:
    empty = {"aliases":{}, "entries":[], "diagnostics":[]}
    selectors = [r for r in coverage.get("selectors",[]) if r["target_type"]=="DIFF_PAIR"]
    if not selectors:
        return empty
    try:
        require(all(s.get("status")=="MAPPED" for s in selectors), "差分选择器未全部映射")
        pairs = select_pairs(folder, coverage, selectors)
        pro, dru = folder/"project.kicad_pro", folder/"project.kicad_dru"
        project = json.loads(pro.read_bytes())
        settings = project["net_settings"]
        require([r["name"] for r in settings["classes"]]==["Default"] and
                all(not v for k,v in settings.items() if k not in {"classes","meta","net_colors"}),
                "已有额外网络类、分配或未知网络设置")
        header, blocks = parse(dru.read_text(encoding="utf8"))
        require(not {b.name for b in blocks}.intersection(TITLES.values()), "规则标题冲突")
        families, scalar, layers = classify(blocks, coverage, pairs)
        bounds = {kind:next(iter(families[kind].values()))[2]["bounds"] for kind in TITLES}
        width = float(bounds["track_width"]["opt"])
        gap = float(bounds["diff_pair_gap"]["opt"])
        default = settings["classes"][0]
        require(default["diff_pair_width"]==width and default["diff_pair_gap"]==gap,
                "网络类的默认目标与源规则不一致")
        member_names = sorted(n for pair in pairs.values() for n in pair.values())
        exact = group_or(f"A.NetName == '{n}'" for n in member_names)
        other = f"((B.Type == 'Track' && B.Width > 0mm) && {exact.replace('A.NetName','B.NetName')})"
        for _, b in scalar:
            b.text=b.text.replace(f'(condition "{TRACK}")',f'(condition "({TRACK}) && !{exact} && !{other}")',1)
        settings["classes"].append({"name":CLASS_NAME,"priority":0,"diff_pair_width":width,"diff_pair_gap":gap})
        settings["netclass_patterns"]=[{"netclass":CLASS_NAME,"pattern":n} for n in member_names]
        aliases, entries = {}, []
        notes = {"track_width":"范围见约束字段，目标线宽见网络类「差分布线」。",
                 "diff_pair_gap":"用于平行耦合段，目标间隙见网络类「差分布线」。",
                 "clearance":"用于同一对的 P、N 走线，包含转弯及扇出。"}
        for kind,title in TITLES.items():
            source = families[kind]
            conditions_by_pair = {pair:row[2]["condition"] for (pair,layer),row in source.items()}
            require(all(r[2]["condition"]==conditions_by_pair[pair] for (pair,layer),r in source.items()),
                    "差分条件随层而变")
            expr = group_or(conditions_by_pair[p] for p in sorted(pairs))
            if len(layers)==1:
                layer = next(iter(layers))
            else:
                layer = "*.Cu"
                gate = group_or([f"L == '{name}'" for name in sorted(layers)] + ["!(L == '*')"])
                expr = f"{gate} && {expr}"
            first, _, _, clause = min(source.values(), key=lambda row: row[0])
            clause = re.sub(r" \(opt [\d.]+mm\)", "", clause)
            for (pair,original_layer), (index,b,r,_) in source.items():
                aliases[b.name] = title
                entries.append({"source":"DIFFER_ENTAIL."+r["field"],"field":r["field"],
                                "source_line":r["source_line"],"status":r["status"],"origin":b.name,
                                "entry":ENTRIES[kind],"rule":title,"pair":pair,"layer":original_layer,
                                "bounds_mm":bounds[kind]})
                blocks[index] = Block(b.name,"")
            blocks[first] = Block(title,f'(rule "{title}"\n  (layer "{layer}")\n  (condition "{expr}")\n  (constraint {clause})\n  # {notes[kind]}\n)\n\n')
        for kind,target,mm in (("track_width","diff_pair_width",width),("diff_pair_gap","diff_pair_gap",gap)):
            row = next(iter(families[kind].values()))[2]
            entries.append({"source":"DIFFER_ENTAIL."+row["field"],"field":"net_settings.差分布线."+target,
                            "source_line":row["source_line"],"status":row["status"],"origin":row["name"],
                            "entry":"板设置 → Net Classes → 差分布线","mm":mm,"nets":member_names})
    except (KeyError, TypeError, ValueError, InvalidOperation, FileNotFoundError) as error:
        empty["diagnostics"].append("保留原有差分规则：" + str(error))
        return empty
    # Conversion runs in a new, unpublished candidate directory.
    dru.write_text(header+"".join(b.text for b in blocks),encoding="utf8")
    pro.write_text(json.dumps(project,ensure_ascii=False,indent=2)+"\n",encoding="utf8")
    return {"aliases":aliases,"entries":entries,"diagnostics":[]}
