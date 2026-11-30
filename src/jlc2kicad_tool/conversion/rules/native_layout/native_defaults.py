"""Move verified source bounds into KiCad's board constraints and native routing defaults."""
from collections import defaultdict
from decimal import Decimal
import json
import re


BLOCK = re.compile(r'^\(rule "([^"\n]+)"\n.*?^\)\s*?$', re.M | re.S)
THROUGH = "(A.Type == 'Via') && A.Via_Type == 'Through'"
VIA_FIELDS = {"via_diameter":"via_diameter", "hole_size":"via_drill"}
TRACK_LINE = re.compile(r"\(constraint track_width \(min (\d+(?:\.\d+)?)mm\) \(opt (\d+(?:\.\d+)?)mm\) \(max (\d+(?:\.\d+)?)mm\)\)")


def _code(block):
    return [s.strip() for s in block.splitlines()[1:-1] if s.strip() and not s.lstrip().startswith("#")]


def _prior_target_matches(blocks, current, kind, target):
    """An inherited target can also come from lower-priority explicit rules."""
    for earlier in blocks:
        if earlier.start() == current.start():
            return True
        for statement in _code(earlier[0]):
            if not statement.startswith(f"(constraint {kind} ") or "(opt " not in statement:
                continue
            value = re.search(r"\(opt (\d+(?:\.\d+)?)mm\)", statement)
            if not value or Decimal(value[1]) != target:
                return False
    return False


def _ordinary_widths(blocks, records, netclasses, default, profiles, replacements, aliases, entries):
    groups = defaultdict(list)
    width_order = [b[1] for b in blocks if any(line.startswith("(constraint track_width ") for line in _code(b[0]))]
    titles = {b[1] for b in blocks}
    for b in blocks:
        fields = records[b[1]]
        if len(fields) != 1:
            continue
        f = fields[0]
        if f.get("ordinary_track_comparison"):
            continue
        if f["type"] != "TRACK" or f["constraint"] != "track_width":
            continue
        lines = _code(b[0])
        bound_lines = [s for s in lines if TRACK_LINE.fullmatch(s)]
        conditions = [s for s in lines if s.startswith('(condition "') and s.endswith('")')]
        layer = f.get("layer", "")
        if (not isinstance(layer,str) or not re.fullmatch(r"F\.Cu|B\.Cu|In(?:[1-9]|[12][0-9]|30)\.Cu", layer)
                or len(lines) != 3 or f'(layer "{layer}")' not in lines
                or len(bound_lines) != 1 or len(conditions) != 1):
            continue
        lo, target, hi = TRACK_LINE.fullmatch(bound_lines[0]).groups()
        if any(Decimal(v) != Decimal(str(f["bounds"].get(k, -1))) for v,k in zip((lo,target,hi), ("min","opt","max"))):
            continue
        # KiCad resolves track width and its implicit differential-pair width by
        # different paths before applying explicit rules. An unbound but recognizable
        # pair must retain the original per-layer target if those paths differ.
        can_delegate = not profiles and _prior_target_matches(blocks, b, "track_width", Decimal(target)) and all(
            c.get(k, default.get(k)) is not None and Decimal(str(c.get(k, default.get(k)))) == Decimal(target)
            for c in netclasses for k in ("track_width", "diff_pair_width"))
        signature = (f.get("source_rule"), conditions[0], lo, target, hi, can_delegate)
        groups[signature].append((b, f, layer, bound_lines[0]))
    for (_, condition, lo, target, hi, can_delegate), items in groups.items():
        layers = [layer for _,_,layer,_ in items]
        indices = [width_order.index(b[1]) for b,*_ in items]
        # Merging across another width rule could change its priority for an
        # undefined-layer query, even if all named layers are disjoint.
        merge = (len(items) > 1 and len(layers) == len(set(layers))
                 and indices == list(range(min(indices), max(indices)+1)))
        merged_name = "常规走线宽度范围"
        if merged_name in titles:
            merge = False
        for idx, (b,f,layer,constraint) in enumerate(items):
            updated = b[0]
            if can_delegate:
                updated = updated.replace(constraint, f"(constraint track_width (min {lo}mm) (max {hi}mm))")
            if merge:
                aliases[b[1]] = merged_name
                if idx:
                    updated = ""
                else:
                    titles.add(merged_name)
                    # L == '*' matches named layers. Its inverse preserves KiCad's
                    # original layerless lookup without enabling future copper layers.
                    gate = " || ".join([f"(L == '{l}')" for l in layers] + ["(!(L == '*'))"])
                    old_expr = condition[len('(condition "'):-2]
                    updated = updated.replace(f'(rule "{b[1]}"', f'(rule "{merged_name}"', 1)
                    updated = updated.replace(f'(layer "{layer}")', '(layer "*.Cu")')
                    updated = updated.replace(condition, f'(condition "({gate}) && ({old_expr})")')
            if updated and can_delegate:
                code = [s for s in updated.splitlines() if not s.lstrip().startswith("#")]
                code.insert(-1,f"  # 线宽允许 {Decimal(lo):f} 至 {Decimal(hi):f} mm。推荐宽度在网络类中设置。")
                updated = "\n".join(code)
            if merge or can_delegate:
                replacements[b[1]] = updated
            entries.append({"source":"TRACK.stroMin/stroDef/stroMax","origin":b[1],"source_line":f.get("source_line"),
                            "entry":"板设置 → Net Classes → Default / Highspeed design → Routing width" if can_delegate else "条件走线宽度规则 / 网络类默认值",
                            "field":"net_settings.Default.track_width" if can_delegate else "track_width",
                            "mm":float(target),"bounds_mm":{"min":float(lo),"max":float(hi)},"layer":layer,
                            "delegated":can_delegate,
                            "note":"目标由网络类提供" if can_delegate else "保留显式推荐值，防止 KiCad 自动识别差分网络时覆盖源普通线宽"})


def apply(folder, coverage):
    dru = folder / "project.kicad_dru"
    pro = folder / "project.kicad_pro"
    raw = dru.read_text(encoding="utf8")
    project = json.loads(pro.read_bytes())
    board = project["board"]["design_settings"]
    settings = board["rules"]
    netclasses = project["net_settings"]["classes"]
    default = next(c for c in netclasses if c["name"] == "Default")
    names = coverage.get("graphical_editor", {}).get("rule_names", {})
    records = defaultdict(list)
    for group in coverage["rules"]:
        for field in group.get("fields", []):
            if field.get("status", "").startswith("MAPPED") and field.get("constraint"):
                records[names.get(field["name"], field["name"])].append(field)
    blocks = list(BLOCK.finditer(raw))
    if len({b[1] for b in blocks}) != len(blocks):
        raise ValueError("Duplicate rule title, cannot locate a unique source record")
    entries = []
    aliases = {}
    replacements = {}
    changed_board = False
    holes = [b for b in blocks if any(line.startswith("(constraint hole_to_hole ") for line in _code(b[0]))]
    if len(holes) == 1:
        b = holes[0]
        fields = records[b[1]]
        if len(fields) == 1:
            field = fields[0]
            value = field.get("bounds", {}).get("min")
            number = re.fullmatch(r"\(constraint hole_to_hole \(min (\d+(?:\.\d+)?)mm\)\)",
                                  _code(b[0])[0]) if len(_code(b[0])) == 1 else None
            if (number and value is not None and field["constraint"] == "hole_to_hole"
                    and field["type"] == "OTHER" and field["field"] == "holeClearance"
                    and not field.get("layer") and not field.get("condition")
                    and set(field["bounds"]) == {"min"} and Decimal(number[1]) == Decimal(str(value))
                    and settings.get("min_hole_to_hole") in (0, float(value))):
                changed_board = settings["min_hole_to_hole"] != float(value)
                settings["min_hole_to_hole"] = float(value)
                replacements[b[1]] = ""
                aliases[b[1]] = None
                entries.append({"source":"OTHER.holeClearance","source_line":field.get("source_line"),
                                "status":field["status"],"origin":b[1],"entry":"板设置 → 设计规则 → Constraints → Minimum hole-to-hole",
                                "field":"board.design_settings.rules.min_hole_to_hole","mm":float(value)})
    for b in blocks:
        fields = records[b[1]]
        if not fields or any(f["type"] != "RADIUS" or f["constraint"] not in VIA_FIELDS or
                             f.get("condition") != THROUGH or f.get("layer") for f in fields):
            continue
        code = _code(b[0])
        if f'(condition "{THROUGH}")' not in code or len(code) != len(fields) + 1:
            continue
        updated = b[0]
        matched = []
        for f in fields:
            kind = f["constraint"]
            native = VIA_FIELDS[kind]
            bounds = f["bounds"]
            if set(bounds) != {"min", "opt", "max"}:
                break
            regex = re.compile(r"\(constraint "+kind+r" \(min (\d+(?:\.\d+)?)mm\) \(opt (\d+(?:\.\d+)?)mm\) \(max (\d+(?:\.\d+)?)mm\)\)")
            m = regex.search(updated)
            if not m or any(Decimal(num) != Decimal(str(bounds[k])) for num,k in zip(m.groups(), ("min","opt","max"))):
                break
            opt = Decimal(str(bounds["opt"]))
            if (not _prior_target_matches(blocks, b, kind, opt) or default.get(native) is None
                    or any(c.get(native, default[native]) is None or Decimal(str(c.get(native, default[native]))) != opt for c in netclasses)):
                break
            updated = updated[:m.start()] + f"(constraint {kind} (min {m[1]}mm) (max {m[3]}mm))" + updated[m.end():]
            matched.append({"source":f"RADIUS.{f['field']}","status":f["status"],"origin":b[1],"source_line":f.get("source_line"),
                            "entry":"板设置 → 设计规则 → Net Classes → Default / 贯通过孔",
                            "field":"net_settings.Default."+native,"mm":float(opt),
                            "bounds_mm":{k:float(bounds[k]) for k in ("min","max")}})
        else:
            replacements[b[1]] = updated
            entries.extend(matched)
    _ordinary_widths(blocks, records, netclasses, default, project.get("tuning_profiles",{}).get("tuning_profiles_impedance_geometric"), replacements, aliases, entries)
    for b in reversed(blocks):
        if b[1] in replacements:
            raw = raw[:b.start()] + replacements[b[1]] + raw[b.end():]
    if replacements:
        dru.write_text(raw, encoding="utf8")
    if changed_board:
        pro.write_text(json.dumps(project, ensure_ascii=False, indent=2)+"\n", encoding="utf8")
    for f in coverage.get("board_constraints", []):
        if f.get("after_uses_kicad_default"):
            continue
        path = f["field"]
        if path.startswith("net_settings.Default."):
            value = default.get(path.rsplit(".", 1)[1])
            entry = "板设置 → 设计规则 → Net Classes → Default"
        elif path.startswith("board.design_settings.rules."):
            value = settings.get(path.rsplit(".", 1)[1])
            entry = "板设置 → 设计规则 → Constraints"
        else:
            continue
        if any(row["field"] == path for row in entries):
            continue
        if value is not None:
            entries.append({"source":f["source"],"entry":entry,"field":path,"mm":value,
                            "status":"原已写入","origin":None})
    return {"entries":entries, "aliases":aliases}
