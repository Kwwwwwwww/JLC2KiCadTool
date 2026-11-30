# 验证 EPRO2 直写工程的本地引用，以及原版 KiCad 保存重开后的内容。
"""Verify a portable direct-written project with a second KiCad reader."""
from __future__ import annotations

from collections import Counter, defaultdict
import csv
from math import dist
from pathlib import Path, PurePosixPath
import xml.etree.ElementTree as ET

from ..conversion.pcb.epro2_geometry import CHORD_MM
from ..kicad.kicad_document import nodes, one, prop, read, value
from .kicad_drc import counts, load, load_full_drc, record_drc_run
from ..conversion.rules.epro2_edge_band import verify_edge_bands
from ..conversion.rules.epro2_boundary_reference import verify_references
from ..conversion.rules.epro2_mask_artwork import verify_artwork_groups
from ..source.epro2 import Epro2Error
from ..source.epro2_design import LIBRARY
from .epro2_footprint_vias import verify_carriers

BOARD_TYPES = ("footprint", "segment", "arc", "via", "zone", "gr_line", "gr_arc", "gr_circle", "gr_poly", "gr_text")


# 检查引用路径是否位于当前工程目录内。
def project_file(folder, name):
    if not isinstance(name, str) or not name or "\\" in name or ":" in name:
        raise Epro2Error(f"non-portable project path {name!r}")
    relative = PurePosixPath(name)
    if relative.is_absolute() or ".." in relative.parts:
        raise Epro2Error(f"project-relative reference escaped its directory: {name!r}")
    file = (folder / name).resolve(strict=True)
    if not file.is_relative_to(folder.resolve()) or not file.is_file():
        raise Epro2Error(f"invalid local project reference {name!r}")
    return file


def libraries(project, *, schematic_only=False):
    targets = []
    prefix = "${KIPRJMOD}/"
    tables = [("sym", ".kicad_sym")] if schematic_only else [("sym", ".kicad_sym"), ("fp", ".pretty")]
    for name, suffix in tables:
        table = f"{name}-lib-table"
        entries = nodes(read(project_file(project, table)), "lib")
        match = [x for x in entries if value(x, "name") == LIBRARY]
        if len(entries) != 1 or len(match) != 1:
            raise Epro2Error(f"{table}: expected one project library")
        uri = value(match[0], "uri")
        if not uri.startswith(prefix) or not uri.endswith(suffix):
            raise Epro2Error(f"{table}: project-relative library URI required: {uri!r}")
        library = uri.removeprefix(prefix)
        if name == "sym":
            path = project_file(project, library)
        else:
            # Directory names are one component, just like the generated table.
            if any(k in library for k in ("\\", "/", ":")):
                raise Epro2Error(f"{table}: invalid directory path")
            path = (project / library).resolve(strict=True)
            if not path.is_relative_to(project.resolve()) or not path.is_dir():
                raise Epro2Error(f"{table}: missing project footprint directory")
        targets.append(path)
    return targets


# 遍历各图页并核对嵌入符号和项目库，检查所需资源能否在工程内找到。
def project_closure(project, *, check_libraries=True, require_electrical_content=True, schematic_only=False):
    from ..conversion.models3d.verify import signature as model_signature
    if not isinstance(load(project_file(project, "project.kicad_pro")), dict):
        raise Epro2Error("invalid KiCad project settings")
    board = []
    if not schematic_only:
        model_signature(project)
        board = read(project_file(project, "project.kicad_pcb"))
        if str(board[0]) != "kicad_pcb":
            raise Epro2Error("invalid PCB envelope")
    visited, actual = set(), []
    used_symbols, sheet_ids = set(), set()
    symbols = normal_symbols = wires = 0
    root = read(project_file(project, "project.kicad_sch"))
    root_id = value(root, "uuid")

    # 用当前递归路径检查循环，用已访问集合检查同一图页被重复引用。
    def visit(name, path, active):
        nonlocal symbols, normal_symbols, wires
        file = project_file(project, name)
        if file in active:
            raise Epro2Error(f"hierarchy cycle through {name!r}")
        if file in visited:
            raise Epro2Error(f"ambiguous repeated page within supported flat-snapshot scope: {name!r}")
        visited.add(file)
        doc = read(file)
        if not doc or str(doc[0]) != "kicad_sch":
            raise Epro2Error(f"incorrect schematic envelope {name!r}")
        cache = {s[1] for s in nodes(one(doc, "lib_symbols") or [], "symbol")}
        counts_ = Counter(str(n[0]) for n in doc if isinstance(n, list) and n)
        actual.append({"file": name, "path": path, "symbols": counts_["symbol"], "wires": counts_["wire"]})
        for symbol in nodes(doc, "symbol"):
            raw = value(symbol, "lib_id")
            if not raw.startswith(LIBRARY + ":") or raw not in cache:
                raise Epro2Error(f"symbol {raw!r} in {name!r} has no local embedded cache")
            used_symbols.add(raw.split(":", 1)[1])
            symbols += 1
            if not prop(symbol, "Reference").startswith("#"):
                normal_symbols += 1
        wires += counts_["wire"]
        for sheet in nodes(doc, "sheet"):
            ident = value(sheet, "uuid")
            if not ident or ident in sheet_ids:
                raise Epro2Error("missing or duplicate local sheet identity")
            sheet_ids.add(ident)
            visit(prop(sheet, "Sheetfile"), path + "/" + ident, (*active, file))

    visit("project.kicad_sch", "/" + root_id, ())
    used_footprints = {footprint[1] for footprint in nodes(board, "footprint")}
    if require_electrical_content and (not normal_symbols or not wires or not used_footprints
                                      or not sum(len(nodes(board, k)) for k in ("segment", "arc"))):
        raise Epro2Error("electrical source produced an empty schematic or board object category")
    sym_lib, *footprint_libraries = libraries(project, schematic_only=schematic_only)
    if check_libraries:
        available = {sym[1] for sym in nodes(read(sym_lib), "symbol")}
        if absent := used_symbols - available:
            raise Epro2Error(f"project symbol library is missing {sorted(absent)}")
        for lib_id in sorted(used_footprints):
            if not lib_id.startswith(LIBRARY + ":"):
                raise Epro2Error(f"non-project footprint {lib_id!r}")
            name = lib_id.split(":", 1)[1]
            footprint = read(project_file(footprint_libraries[0], name + ".kicad_mod"))
            if str(footprint[0]) != "footprint" or footprint[1] != name:
                raise Epro2Error(f"wrong footprint identity in project library for {lib_id!r}")
    return {"pages": actual, "symbol_instances": symbols, "electrical_instances": normal_symbols,
            "wire_segments": wires, "used_symbol_ids": sorted(used_symbols),
            "used_footprint_ids": sorted(used_footprints),
            "board_counts": {kind: len(nodes(board, kind)) for kind in BOARD_TYPES}}


# 保留同一位号和引脚号对应的全部节点，供后续识别重复定义和歧义。
def xml_endpoints(path):
    """Keep original node occurrences, unannotated nodes, and source sheet paths."""
    root = ET.parse(path).getroot()
    components = defaultdict(list)
    for c in root.findall("./components/comp"):
        ref = c.attrib["ref"]
        path_ = c.find("sheetpath")
        libsource = c.find("libsource")
        row = {"ref": ref, "value": c.findtext("value"), "footprint": c.findtext("footprint"),
               "sheet_names": path_.get("names") if path_ is not None else None,
               "sheet_uuids": path_.get("tstamps") if path_ is not None else None,
               "instance_uuids": (c.findtext("tstamps") or "").split(),
               "lib": libsource.get("lib") if libsource is not None else None,
               "part": libsource.get("part") if libsource is not None else None}
        components[ref].append(row)
    endpoints = defaultdict(list)
    for i, n in enumerate(root.findall("./nets/net")):
        for node in n.findall("node"):
            key = node.get("ref", ""), node.get("pin", "")
            endpoints[key].append({"net": n.attrib["name"], "net_index": i,
                                   "net_code": n.get("code"), "pinfunction": node.get("pinfunction"),
                                   "pintype": node.get("pintype"), "components": components.get(key[0], [])})
    return endpoints, components


def export_netlist(runner, project, target, label):
    runner.run(["sch", "export", "netlist", "--format", "kicadxml", "-o", str(target),
                "project.kicad_sch"], project, label)
    ends, comps = xml_endpoints(target)
    if not ends or not comps:
        raise Epro2Error("KiCad exported an empty schematic netlist")
    return ends, comps


# 按引脚的同网伙伴比较连通性，并单独核对源端明确指定的目标网名。
def source_partition(terminals, endpoints):
    """Compare logical pin groups, including shared pin numbers and unnamed nets."""
    source = defaultdict(list)
    for row in terminals:
        source[row["ref"], row["pin"]].append(row)
    source_only = sorted(source.keys() - endpoints.keys())
    readback_only = sorted(endpoints.keys() - source.keys())
    left, right = defaultdict(set), defaultdict(set)
    paired, names, conflicts, shared = {}, [], [], []
    for key in sorted(source.keys() & endpoints.keys()):
        rows, xml = source[key], endpoints[key]
        groups = {r["source_group"] for r in rows}
        networks = {(r["net_index"], r["net"]) for r in xml}
        explicit = {r["target_net"] for r in rows if r["target_net"]}
        unique = bool(all(key) and len(groups) == len(networks) == 1)
        same_net = False
        if unique:
            group, = groups
            (index, name), = networks
            same_net = not explicit or explicit == {name}
            if not same_net:
                names.append({"pin": key, "expected": next(iter(explicit)) if len(explicit) == 1 else sorted(explicit),
                              "readback": name})
            paired[key] = (group, index)
            left[group].add(key)
            right[index].add(key)
        else:
            conflicts.append({"pin": key, "source_pins": rows, "readback_nodes": xml})
        if len(rows) > 1:
            shared.append({"pin": key, "same_net": same_net, "source_pins": rows, "readback_nodes": xml})
    differences = []
    for key, (group, index) in paired.items():
        if left[group] != right[index]:
            differences.append({"pin": key, "source": source[key][0], "readback_net": endpoints[key][0]["net"],
                                "missing_partners": sorted(left[group] - right[index]),
                                "extra_partners": sorted(right[index] - left[group])})
    failed = any((source_only, readback_only, names, differences, conflicts))
    return {"status": "FAILED" if failed else "PASSED",
            "matched_unique_pins": sum(len(source[k]) == len(endpoints[k]) == 1 for k in paired),
            "all_source": sum(map(len, source.values())), "all_readback": sum(map(len, endpoints.values())),
            "source_only": source_only, "readback_only": readback_only,
            "ambiguous": [k for k in sorted(source.keys() | endpoints.keys())
                          if len(source.get(k, ())) > 1 or len(endpoints.get(k, ())) > 1],
            "conflicting_readback_pins": conflicts, "changed_connectivity": differences,
            "named_net_differences": names, "shared_pin_numbers": shared}


def _sexpr_values(items):
    return [_sexpr_values(x) if isinstance(x, list) else x if isinstance(x, (int, float)) else str(x)
            for x in items]


# 提取保存重开前后可比较的板上对象、属性和几何。
def _board_inventory(board):
    records = {}
    grouped = {str(item) for obj in nodes(board, "group") for item in (one(obj, "members") or [])[1:]}

    def add(obj, parent=None):
        kind = str(obj[0])
        key = value(obj, "uuid")
        if not key or key in records:
            raise Epro2Error(f"invalid or duplicated PCB {kind} UUID {key!r}")
        xyz = {}
        for field in ("at", "start", "mid", "end", "center"):
            node = one(obj, field)
            if node:
                xyz[field] = list(node[1:3])
                if field == "at":
                    xyz["angle"] = (node[3] if len(node) > 3 else 0) % 360
        names = {}
        for field in ("net", "width", "drill", "size", "tenting"):
            node = one(obj, field)
            if node:
                names[field] = _sexpr_values(node[1:])
        if kind == "via" and value(obj, "start_end_only"):
            names["start_end_only"] = str(value(obj, "start_end_only"))
        if kind.startswith(("gr_", "fp_")):
            for field in ("stroke", "fill"):
                node = one(obj, field)
                if node:
                    names[field] = _sexpr_values(node[1:])
            if key in grouped:
                names["grouped"] = True
            if value(obj, "locked"):
                names["locked"] = True
        points = one(obj, "pts")
        if points:
            names["points"] = _sexpr_values(points[1:])
        if kind == "zone":
            for field in ("polygon", "priority", "name", "min_thickness", "connect_pads"):
                node = one(obj, field)
                if node:
                    names[field] = _sexpr_values(node[1:])
        if kind == "gr_text":
            names["text"] = str(obj[1])
        layer = one(obj, "layers") or one(obj, "layer")
        if layer:
            names["layer_set"] = sorted(str(v) for v in layer[1:])
        keepout = one(obj, "keepout")
        if keepout:
            names["keepout"] = sorted([str(x) for x in v] for v in keepout[1:])
        if kind == "pad":
            names["pad_attributes"] = [str(v) for v in obj[2:4]]
            for field in ("primitives", "options", "roundrect_rratio", "solder_mask_margin",
                          "solder_paste_margin", "property", "pintype", "pinfunction"):
                matches = nodes(obj, field)
                if matches:
                    names[field] = _sexpr_values(matches)
        records[key] = {"kind": kind, "parent": parent, "id": obj[1] if kind in ("pad", "footprint") else None,
                        "geometry": xyz, "attributes": names}
        return key

    for obj in nodes(board, "footprint"):
        uid = add(obj)
        for kind in ("pad", "fp_line", "fp_arc", "fp_circle", "fp_poly", "zone"):
            for child in nodes(obj, kind):
                add(child, uid)
    for kind in BOARD_TYPES[1:]:
        for obj in nodes(board, kind):
            add(obj)
    return records


def _ordered_endpoints(geometry):
    return sorted((tuple(geometry["start"]), tuple(geometry["end"])))


def _technical_graphic_identity(record):
    if not record or record["kind"] not in ("gr_line", "gr_poly"):
        return None
    attrs = record["attributes"]
    if attrs.get("layer_set") not in (["F.Fab"], ["B.Fab"]) or any(
            attrs.get(k) for k in ("net", "locked", "grouped")):
        return None
    attrs = dict(attrs)
    if record["kind"] == "gr_line":
        outline = _ordered_endpoints(record["geometry"])
    else:
        points = [tuple(p[1:]) for p in attrs.pop("points")]
        # The first vertex and winding of a closed assembly outline are
        # immaterial, but the connectivity between vertices is significant.
        i = points.index(min(points))
        ring = points[i:] + points[:i]
        outline = min(ring, [ring[0], *ring[:0:-1]])
    def freeze(item):
        return tuple(freeze(x) for x in item) if isinstance(item, (list, tuple)) else item

    return record["kind"], freeze(sorted(attrs.items())), freeze(outline)


def _canonical_pad_polygon(attributes):
    """Recognize only the direct writer's single filled, straight-edged polygon."""
    primitives = attributes.get("primitives")
    if not primitives or len(primitives) != 1 or len(primitives[0]) != 2:
        return None
    polygon = primitives[0][1]
    if not isinstance(polygon, list) or polygon[:1] != ["gr_poly"] or len(polygon) != 4:
        return None
    pts = one(polygon, "pts")
    if not pts or one(polygon, "fill") != ["fill", "yes"] or one(polygon, "width") != ["width", 0]:
        return None
    ring = [tuple(p[1:]) for p in pts[1:] if isinstance(p, list) and len(p) == 3 and p[0] == "xy"
            and all(type(v) in (int, float) for v in p[1:])]
    if len(ring) != len(pts) - 1 or len(ring) < 3:
        return None
    closed = ring[-1] == ring[0]
    if closed:
        ring.pop()
    if len(ring) < 3 or len(set(ring)) != len(ring):
        return None
    start = ring.index(min(ring))
    ring = ring[start:] + ring[:start]
    return tuple(child[0] for child in polygon[1:]), closed, min(ring, [ring[0], *reversed(ring[1:])])


# 比较对象清单，并在各对象允许的范围内处理 KiCad 原生保存造成的表示差异。
def _roundtrip_geometry(before, after):
    """Verify actual object geometry and report equivalent native formatting."""
    different, normalizations = [], []
    max_delta = 0.0
    retained_docs = {identity: key for key, record in after.items()
                     if (identity := _technical_graphic_identity(record))}
    for key in sorted(before.keys() | after.keys()):
        a, b = before.get(key), after.get(key)
        if not a or not b:
            retained = retained_docs.get(_technical_graphic_identity(a)) if not b else None
            if retained:
                normalizations.append({"type": "native_assembly_duplicate", "source_uuid": key,
                                       "retained_uuid": retained})
            else:
                different.append({"uuid": key, "before": a, "after": b})
            continue
        ag, bg = a["geometry"], b["geometry"]
        attrs_a, attrs_b = a["attributes"], b["attributes"]
        different_fields = {k for k in attrs_a.keys() | attrs_b.keys() if attrs_a.get(k) != attrs_b.get(k)}
        if a["kind"] == b["kind"] == "pad" and different_fields == {"primitives"}:
            ring = _canonical_pad_polygon(attrs_a)
            if ring is not None and ring == _canonical_pad_polygon(attrs_b):
                different_fields.clear()
                normalizations.append({"type": "closed_pad_polygon_order", "uuid": key})
        if (different_fields or any(a[k] != b[k] for k in ("kind", "parent", "id"))
                or ag.keys() != bg.keys()):
            different.append({"uuid": key, "before": a, "after": b})
            continue
        if a["kind"] in ("fp_arc", "gr_arc") and ag != bg:
            # KiCad can reverse a graphic arc and recompute its analytic middle
            # point during native save. Require both exact endpoints and the
            # same curve to the writer's declared 50 nm chord tolerance.
            mid_delta = dist(ag["mid"], bg["mid"])
            if _ordered_endpoints(ag) == _ordered_endpoints(bg) and mid_delta <= CHORD_MM:
                normalizations.append({"type": "native_arc_reparameterized", "uuid": key,
                                       "midpoint_delta_mm": mid_delta})
                continue
        residual = max((abs(ag[g]-bg[g]) if g == "angle" else dist(ag[g], bg[g]) for g in ag), default=0)
        max_delta = max(max_delta, residual)
        if residual > .0000011:
            different.append({"uuid": key, "coordinate_delta_mm": residual, "before": a, "after": b})
    return {"objects_before": len(before), "objects_after": len(after), "max_coordinate_delta_mm": max_delta,
            "differences": different, "native_normalizations": normalizations}


def readback(runner, project, source, *, thorough=True, report=None, drc_before_save=False):
    """Round-trip the deliverables in their output directory."""
    # 在交付目录直接打开工程，报告和原生导出证据仍写入工作目录。
    from ..conversion.models3d.verify import signature as model_signature
    model_before=model_signature(project)
    before = project_closure(project)
    output = runner.work
    ends, comps = export_netlist(runner, project, output / "candidate.xml", "sch-netlist")
    partition = source_partition(source["pins"], ends)
    if report is None:
        report = {}
    report.update(project=str(project / "project.kicad_pro"), before=before,
                  source_partition=partition, xml_components=len(comps))
    if partition["status"] == "FAILED":
        report["release_blocker"] = "KiCad netlist differs from source pins, connectivity or explicit mapped net names"
    if thorough:
        lib_output = output / "reopened-libraries"
        lib_output.mkdir(exist_ok=True)
        sym, fp = libraries(project)
        target_sym, target_fp = lib_output / sym.name, lib_output / fp.name
        runner.run(["sym", "upgrade", "--force", "-o", str(target_sym), str(sym)], project, "sym-library-reopen")
        runner.run(["fp", "upgrade", "--force", "-o", str(target_fp), str(fp)], project, "fp-library-reopen")
        used = set(before["used_symbol_ids"])
        fp_names = {item.split(":", 1)[1] for item in before["used_footprint_ids"]}
        if used - {x[1] for x in nodes(read(target_sym), "symbol")} or fp_names - {
                p.stem for p in target_fp.glob("*.kicad_mod")}:
            raise Epro2Error("KiCad library round-trip lost an in-use symbol or footprint")
        report["library_roundtrip"] = {"symbols": len(used), "footprints": len(fp_names)}
        if model_signature(project,library_folder=target_fp)['library']!=model_before['library']:
            raise Epro2Error('Native footprint library save changed 3D bindings')
        pos = output / "positions.csv"
        runner.run(["pcb", "export", "pos", "--format", "csv", "--units", "mm", "--side", "both",
                    "-o", str(pos), "project.kicad_pcb"], project, "pcb-positions")
        with pos.open(encoding="utf-8-sig", newline="") as f:
            placement_rows = list(csv.DictReader(f))
        board_before = read(project / "project.kicad_pcb")
        coverage_path = project / "rule-coverage.json"
        coverage=load(coverage_path) if coverage_path.is_file() else {}
        band_report=coverage.get('regional_edge_bands')
        boundary_report=coverage.get('source_boundary_references')
        mask_report=coverage.get('literal_mask_artwork')
        via_report=coverage.get('footprint_vias')
        copper_layers=[str(r[1]) for r in one(board_before,'layers')[1:] if str(r[1]).endswith('.Cu')] if via_report else []
        verify_carriers(board_before,via_report,copper_layers)
        if via_report:
            for name in {r['library'] for r in via_report['objects']}:
                verify_carriers(read(target_fp / (name + '.kicad_mod')),via_report,copper_layers,library=name)
        verify_artwork_groups(board_before,mask_report)
        if mask_report and mask_report.get('applied'):
            for name, groups in mask_report['libraries'].items():
                verify_artwork_groups(read(target_fp / (name + '.kicad_mod')),
                                      {'schema': 1, 'applied': True, 'groups': groups})
        verify_references(board_before,boundary_report)
        verify_edge_bands(board_before,band_report,boundary_report)
        placed = Counter(prop(fp, "Reference") for fp in nodes(board_before, "footprint"))
        if not placement_rows or Counter(row["Ref"] for row in placement_rows) != placed:
            raise Epro2Error("KiCad PCB placement export differs from the written footprint inventory")
        report["exported_placements"] = len(placement_rows)
        runner.run(["sch", "erc", "--severity-all", "--format", "json",
                    "-o", str(output / "erc.json"), "project.kicad_sch"], project, "sch-erc")
        erc = load(output / "erc.json")
        erc_rows = [v for sheet in erc.get("sheets", []) for v in sheet.get("violations", [])]
        report["erc"] = {"counts": dict(Counter(v["severity"] for v in erc_rows)),
                         "by_type": dict(Counter(v["type"] for v in erc_rows)), "reported_sheets": len(erc.get("sheets", []))}
        for flag in ("lib_symbol_issues",):
            if any(v.get("type") == flag for v in erc_rows):
                raise Epro2Error("KiCad reported an unresolved project symbol library")
        # 先准备并保存重铺板，再对重开的板运行完整 DRC。
        report["drc_status"] = "FAILED"
        report["drc_protocol"] = runner.prepare_readback_board(project, drc_before_save=drc_before_save)
        reopened_path = output / "drc-reopened.json"
        result = runner.run(["pcb", "drc", "--schematic-parity", "--severity-all", "--all-track-errors",
                             "--format", "json", "-o", str(reopened_path), "project.kicad_pcb"],
                            project, "pcb-reopened", timeout=14400)
        raw = load_full_drc(reopened_path)
        record_drc_run(report["drc_protocol"], result, reopened_path.name)
        # COMPLETED 表示已取得完整 DRC 报告，违规数量由各分项记录。
        report.update(drc_status="COMPLETED", drc=counts(raw),
                      parity=dict(Counter(x["type"] for x in raw["schematic_parity"])),
                      unconnected_items=len(raw["unconnected_items"]))
        after = project_closure(project)
        board_after = read(project / "project.kicad_pcb")
        verified_vias=verify_carriers(board_after,via_report,copper_layers)
        if via_report:report['verified_source_footprint_vias']=verified_vias
        verify_artwork_groups(board_after,mask_report)
        verify_references(board_after,boundary_report)
        verify_edge_bands(board_after,band_report,boundary_report)
        if boundary_report and boundary_report.get('applied'):
            report['verified_source_boundary_references']=len(boundary_report['shape_variants'])
        if band_report and band_report["bands"]:
            report["verified_edge_bands"] = [b["name"] for b in band_report["bands"]]
        geometry = _roundtrip_geometry(_board_inventory(board_before), _board_inventory(board_after))
        report["roundtrip_object_audit"] = geometry
        zones = nodes(board_after, "zone")
        invalid = [x for x in raw.get("violations", []) if x.get("type") == "invalid_outline"]
        n_filled = sum(bool(nodes(z, "filled_polygon")) for z in zones)
        report.update(after=after, filled_zones=n_filled, invalid_outline=len(invalid))
        # Track and footprint counts are invariant across a refill and native
        # save. Edge/graphic formatting may change without losing objects.
        if any(before["board_counts"][k] != after["board_counts"][k] for k in ("footprint", "segment", "arc", "via", "zone")):
            report["release_blocker"] = "KiCad save changed source-derived object counts"
        elif geometry["differences"]:
            report["release_blocker"] = "KiCad save changed source-derived PCB attributes or geometry"
        elif invalid or (any(not one(z, "keepout") for z in zones) and not n_filled):
            report["release_blocker"] = "KiCad could not fill the source-derived board outline/zones"
    # 最后核对板、库和模型文件的签名，确认保存重开保留了绑定与资源。
    report['models3d_roundtrip']=model_signature(project)==model_before
    if not report['models3d_roundtrip']:report['release_blocker']='Native PCB save changed 3D bindings or assets'
    return report
