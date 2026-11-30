# 编排 EPRO2 直写、工程交付、原版 KiCad 验证和各项状态汇总。
"""Standalone Python EPRO2 writer, validated with stock KiCad."""
from __future__ import annotations

from pathlib import Path
import shutil
import sys
from time import perf_counter
from traceback import format_exc

from .. import __version__
from ..conversion.pcb.epro2_board import pcb_components, render_board
from ..conversion.pcb.epro2_via_lands import fixed_land_policy, apply_empty_land_pair_rules
from ..conversion.pcb.epro2_footprint_vias import prepare as prepare_footprint_vias, materialize as materialize_footprint_vias
from ..conversion.rules.epro2_footprint_vias import apply as apply_footprint_via_rules
from ..conversion.rules.matrix_ir import compile_matrices
from ..project.writer import write_custom_rules, write_project_files
from ..conversion.rules.epro2_edge_band import apply_edge_bands,apply_pad_edge_bands
from ..conversion.rules.epro2_emit import apply_plan, coverage_report, render_rules, write_coverage
from ..conversion.rules.epro2_gui import render_graphical_rules
from ..conversion.rules.epro2_map import plan_rules
from ..conversion.rules.epro2_model import closed_testpoint_paste
from ..conversion.rules.epro2_scoped import apply_scoped_rules
from ..conversion.rules.epro2_distance import apply_copper_distance_comparison
from ..conversion.rules.epro2_length import apply_length_model
from ..conversion.rules.epro2_slots import apply_slot_clearances
from ..conversion.rules.epro2_via_slots import apply_via_slot_clearances
from ..conversion.rules.epro2_pad_edges import apply_pad_edge_clearances
from ..conversion.rules.epro2_rect_slots import apply_rect_slot_clearances
from ..conversion.rules.epro2_boundary_reference import apply_boundary_references
from ..conversion.rules.epro2_mask_artwork import apply_mask_artwork
from ..conversion.rules.epro2_thermal_spokes import apply_thermal_spoke_floor
from ..conversion.rules.epro2_footprint_regions import apply_region_rules
from ..conversion.rules.epro2_track_width import apply_track_width_comparison
from ..conversion.rules.epro2_track_classes import apply_track_classes
from ..conversion.rules.epro2_direct_rules import direct_rule_set, direct_via_comparison
from ..conversion.rules.epro_diffpairs import plan_names
from ..conversion.rules.native_layout.rule_layout import apply as apply_rule_layout
from ..conversion.schematic.epro2_schematic import render_schematic
from ..settings import default_kicad_cli
from ..source.epro import safe_name
from ..source.epro2 import Epro2Error, read_epro2
from ..source.epro2_design import Coverage, DesignCatalog, library_names
from ..verify.epro2_readback import project_closure, readback
from ..project.project_files import asset_hashes, reserve_summary, save_json as _save
from ..verify.kicad_drc import KiCadRunner
from ..native.precision import write_launcher, read_profile


# 生成差分对以及含字面斜杠的网络别名，并记录网络名称的源依据。
def source_aliases(pcb):
    declared = {r.identifier[1]: r for r in pcb.records if r.kind == "NET"}
    referenced = {}
    for row in pcb.records:
        if isinstance(row.data, dict):
            name = row.data.get("netName") or row.data.get("padNet")
            if name:
                referenced.setdefault(name, row)
    sources = {**referenced, **declared}
    rows = []
    for name in sorted(sources):
        data = declared[name].data if name in declared else {}
        rows.append(["NET", name, None, None, None, data.get("differentialName"),
                     int(data.get("isPositiveNet", False))])
    entries = plan_names(rows)
    for e in entries:
        e.pop("source_record")
        e.update(basis="V3 NET.differentialName and NET.isPositiveNet; 10.0.6 MatchDpSuffix",
                 source_line=declared[e["old"]].line)
    pairs = {entry["old"]: entry["new"] for entry in entries}
    ordinary = sorted(name for name in sources if "/" in name and name not in pairs)
    if ordinary:
        # EPRO2 names are flat. A literal slash in a KiCad global label is escaped
        # in the board net identifier, including in A.NetName/B.NetName predicates.
        # 按目标板端名称检查碰撞，避免不同源网络被写成同一个 KiCad 标识。
        targets = {}
        for name in sources:
            target = pairs.get(name, name.replace("/", "{slash}"))
            targets.setdefault(target.casefold(), []).append(name)
        for name in ordinary:
            target = name.replace("/", "{slash}")
            owners = targets[target.casefold()]
            if len(owners) != 1 or "{slash}" in name:
                raise Epro2Error(f"ambiguous literal slash in board net {target!r}: {sorted(owners)!r}")
            entries.append(dict(old=name, new=target, schematic=name, kind="literal_slash",
                                basis="EPRO2 literal NET name; KiCad global label and PCB net identifier",
                                source_line=sources[name].line))
    return entries


# 转换单个完整设计，依次组装原理图、PCB 和规则，再调用公共写出模块。
def write_design(design, folder, *, gui_rules=False, cli=None, native_threads=1, shadow_ir=False):
    evidence = Coverage(design.snapshot)
    try:
        fp_names = library_names(d for d in design.docs.values() if d.kind == "FOOTPRINT")
        sym_names = library_names(d for d in design.docs.values() if d.kind == "SYMBOL")
        net_map = source_aliases(design.pcb)
        renames = {x["old"]: x["new"] for x in net_map}
        label_names = {x["old"]: x.get("schematic", x["new"]) for x in net_map}
        # 先整理板端元件和焊盘网络，让原理图与 PCB 共用已确认的引脚信号。
        instances, pads, signals = pcb_components(design, evidence)
        from ..conversion.schematic.board_associations import pinless_mounts, placed_footprints
        unsafe_names = {row.data["padNet"] for ident, rows in pads.items() for row in rows.values()
                        if (instances[ident][0].ref, row.identifier[2]) not in signals}
        sheets, sym, links, topology = render_schematic(design, sym_names, fp_names, label_names, signals, evidence,
                                                       board_claims=placed_footprints(instances),
                                                       unsafe_names=unsafe_names, pinless=pinless_mounts(design, instances, pads))
        # 过孔铜盘、封装内过孔及测试点钢网取决于源规则，需在生成 PCB 前解析。
        model, rule_adaptations = direct_rule_set(design.pcb)
        design, footprint_via_context = prepare_footprint_vias(design, instances, pads, model, evidence)
        via_comparison = direct_via_comparison(design.pcb, design.snapshot.project.get("editorVersion"))
        via_lands = fixed_land_policy(model, design.snapshot.project.get("editorVersion"), via_comparison, design.pcb)
        board, footprints, zones, placement = render_board(design, instances, pads, links, fp_names, renames, evidence,
                                                           via_land_policy=via_lands, via_context=footprint_via_context,
                                                           close_test_paste=closed_testpoint_paste(model))
        # 从 PCB 放置证据中取出规则映射要用的板框、槽孔与封装区域。
        main_outline = placement.pop("main_outline_members")
        circular_slots = placement.pop("circular_slot_members")
        region_context = placement.pop('footprint_region_context', None)
        settings = {"meta": {"filename": "project.kicad_pro", "version": 1},
                    "net_settings": {"classes": [{"name": "Default"}], "meta": {"version": 4}},
                    "board": {"design_settings": {"defaults": {}, "rules": {},
                                                  "rule_severities": {"solder_mask_bridge": "ignore"}}},
                    "sheets": [[design.root, ""]]}
        pour_trace = {} if shadow_ir else None
        rules = plan_rules(design.pcb, model, [], board, renames=renames, direct_zones=zones,
                           via_size_comparison=via_comparison, pour_trace=pour_trace)
        rule_text = None
        floors = stackup = None
        scoped_coverage = None
        # 全量规划遇到阻塞时，尝试仅对已经确认的作用域写出规则，并报告其余限制。
        if rules.errors:
            scoped = apply_scoped_rules(rules, design.pcb, model, board, settings, placement["offset_mm"],
                                        design.snapshot.project.get("editorVersion"), renames,
                                        outline_members=main_outline, pour_trace=pour_trace)
            if scoped:
                rules, rule_text, floors, scoped_coverage = scoped
                evidence.issue(design.pcb, None, "EPRO2 rule application is partial",
                               blocked_scopes=scoped_coverage["blocked_scopes"])
            else:
                evidence.issue(design.pcb, None, "EPRO2 rule application is blocked", errors=rules.errors)
        else:
            rule_text, floors, stackup = apply_plan(rules, design.pcb, model, board, settings)
        # 把线宽硬约束与网络类布线推荐值分别写到对应的规则和项目设置中。
        track_classes = []
        track_comparison = None
        if rule_text is not None:
            track_comparison = apply_track_width_comparison(
                rules, design.pcb, model, board, renames, design.snapshot.project.get("editorVersion"))
            track_classes = apply_track_classes(model, rules, track_comparison, settings, renames)
            if track_comparison and track_comparison["ordinary_width_rules"]:
                rule_text = render_rules(rules)
            if track_comparison and track_comparison["blocked"]:
                evidence.issue(design.pcb, None, "ordinary TRACK comparison is blocked in listed scopes",
                               blocked_scopes=track_comparison["blocked"])
        else:
            track_classes = apply_track_classes(model, rules, None, settings, renames)
        band_report = None
        copper_comparison = None
        length_model = None
        slot_report = None
        via_slot_report = None
        via_slot_trace = {} if shadow_ir else None
        pad_edge_report = None
        rect_slot_report = None
        boundary_report = None
        if rule_text is not None:
            # 有可用规则时，再依据实际板上对象和源作用域适配槽孔间距。
            slot_report = apply_slot_clearances(rules, board, design.pcb, model, circular_slots,
                                                scoped_coverage["scope_areas"] if scoped_coverage else [],
                                                design.snapshot.project.get("editorVersion"))
            if slot_report["written"]:
                rule_text = render_rules(rules)
            if slot_report["blocked"]:
                evidence.issue(design.pcb, None, "source circular slot clearance mapping is partial",
                               blocked_scopes=slot_report["blocked"])
        if rule_text is not None:
            # 适配源差分对等长和铜间距语义，记录未能确认的作用域。
            length_model = apply_length_model(rules, design.pcb, design.docs.values(), board, renames,
                                              design.snapshot.project.get("editorVersion"))
            if length_model["written"]:
                rule_text = render_rules(rules)
            if length_model["blocked"]:
                evidence.issue(design.pcb, None, "source differential length model is partial",
                               blocked_scopes=length_model["blocked"])
            copper_comparison = apply_copper_distance_comparison(rules, design.snapshot.project.get("editorVersion"))
            if copper_comparison["written"]:
                rule_text = render_rules(rules)
            if copper_comparison["blocked"]:
                evidence.issue(design.pcb, None, "ordinary copper comparison is blocked in listed scopes",
                               blocked_scopes=copper_comparison["blocked"])
        if rule_text is not None and scoped_coverage:
            band_report = apply_edge_bands(rules, board, settings, cli or default_kicad_cli(), folder)
            if band_report and band_report["bands"]:
                rule_text = render_rules(rules)
        if rule_text is not None:
            # 补充固定铜环、过孔对槽孔、焊盘对板边和矩形槽等需要板上几何的间距规则。
            via_lands["pair_rule_adapter"] = apply_empty_land_pair_rules(rules, board, design.pcb, via_lands)
            if via_lands["pair_rule_adapter"]["written"]:
                rule_text = render_rules(rules)
            via_slot_report = apply_via_slot_clearances(
                rules, board, design.pcb, model, scoped_coverage['scope_areas'] if scoped_coverage else [],
                design.snapshot.project.get('editorVersion'), via_lands, trace=via_slot_trace)
            if via_slot_report['written']:
                rule_text = render_rules(rules)
            if via_slot_report['blocked']:
                evidence.issue(design.pcb, None, 'source via/slot coupled clearance is partial',
                               blocked_scopes=via_slot_report['blocked'])
            pad_edge_report = apply_pad_edge_clearances(
                rules, board, design.pcb, model, instances,
                scoped_coverage['scope_areas'] if scoped_coverage else [], design.snapshot.project.get('editorVersion'))
            if pad_edge_report['written']:
                rule_text = render_rules(rules)
            if pad_edge_report['blocked']:
                evidence.issue(design.pcb, None, 'source PTH copper/drill edge mapping is partial',
                               blocked_scopes=pad_edge_report['blocked'])
            pad_band_report=apply_pad_edge_bands(rules,board,settings,cli or default_kicad_cli(),folder)
            if pad_band_report:
                pad_edge_report['edge_bands']=pad_band_report
                if pad_band_report['bands']:
                    if band_report is None:band_report=dict(bands=[],retained_native=[])
                    band_report['bands'].extend(pad_band_report['bands'])
                    rule_text=render_rules(rules)
            rect_slot_report = apply_rect_slot_clearances(
                rules, board, design.pcb, model, scoped_coverage['scope_areas'] if scoped_coverage else [],
                design.snapshot.project.get('editorVersion'), via_lands, placement['offset_mm'])
            if rect_slot_report['written']:
                rule_text = render_rules(rules)
            if rect_slot_report['blocked']:
                evidence.issue(design.pcb, None, 'source rectangular-slot copper/drill mapping is partial',
                               blocked_scopes=rect_slot_report['blocked'])
            # 根据槽孔映射结果处理源边界参照，应用后重新生成规则文本。
            boundary_report=apply_boundary_references(rules,board,rect_slot_report,
                design.snapshot.project.get('editorVersion'),cli or default_kicad_cli(),folder)
            if boundary_report['applied']:
                rule_text=render_rules(rules)
            if boundary_report['blocked']:
                evidence.issue(design.pcb,None,'source crossing-slot material mapping is partial',
                               blocked_scopes=boundary_report['blocked'])
        # 处理受支持的阻焊图形余量和热焊盘辐条规则，再应用封装区域规则。
        mask_artwork = None
        if rule_text is not None:
            mask_artwork = apply_mask_artwork(rules, board, footprints, model)
            if mask_artwork["applied"]:
                rule_text = render_rules(rules)
            if mask_artwork["blocked"]:
                evidence.issue(design.pcb, None, "literal mask artwork expansion mapping is partial",
                               blocked_scopes=mask_artwork["blocked"])
        thermal_spokes = None
        if rule_text is not None:
            thermal_spokes = apply_thermal_spoke_floor(rules, design.snapshot.project.get("editorVersion"))
            if thermal_spokes["written"]:
                rule_text = render_rules(rules)
            if thermal_spokes["blocked"]:
                evidence.issue(design.pcb, None, "source thermal spoke compatibility is partial",
                               blocked_scopes=thermal_spokes["blocked"])
        footprint_regions = apply_region_rules(rules if rule_text is not None else None, board, region_context)
        if footprint_regions is not None:
            if footprint_regions['rules']:
                rule_text = render_rules(rules)
            if footprint_regions['blocked']:
                evidence.issue(design.pcb, None, 'source footprint REGION mapping is partial',
                               blocked_scopes=footprint_regions['blocked'])
        # 按需建立 Shadow Rule IR，跟踪后续合并或改名的规则对应哪些源条目。
        shadow = None
        if rule_text is not None and shadow_ir:
            from ..audit.shadow_ir import ShadowRuleIR
            shadow = ShadowRuleIR(design.pcb, design.docs.values(), model, rules, renames,
                                  areas=scoped_coverage["scope_areas"] if scoped_coverage else (),
                                  geometry=evidence.objects, pour_trace=pour_trace, via_slot_trace=via_slot_trace)
        matrix_compilation = compile_matrices(rules, shadow=shadow) if rule_text is not None else None
        if matrix_compilation and matrix_compilation['removed_rules']:
            rule_text = render_rules(rules)
        # 规则身份确定后，把封装内过孔的内部投影落实为板和库中的镀通焊盘。
        footprint_vias = None
        if footprint_via_context['items']:
            if rule_text is None:raise Epro2Error('footprint VIA mapping requires verified source rules')
            role_report=apply_footprint_via_rules(rules, board, footprint_via_context)
            footprint_vias=materialize_footprint_vias(board,footprints,fp_names,footprint_via_context,evidence)
            footprint_vias['rules']=role_report
            rule_text=render_rules(rules)
        # 汇总源字段、目标规则和受阻作用域，并合并各专项映射证据。
        coverage = coverage_report(rules, model, floors=floors or (), stackup=stackup)
        coverage["track_classes"] = track_classes
        class_by_line = {c["source_line"]: c for c in track_classes}
        for selector in coverage["selectors"]:
            item = class_by_line.get(selector["line"])
            if item and item.get("hard_rules") and (item["status"] == "MAPPED" or item.get("affected_members")):
                selector.update(status="MAPPED", reason="ordinary TRACK enforced by generated width rules",
                                generated_rule_count=len(item["hard_rules"]), track_rules=item["hard_rules"],
                                track_class_editability=item["status"])
            if item and item["status"] == "MAPPED":
                selector.update(status="MAPPED", reason="TRACK preference delegated to project net class",
                                track_class=item["name"], track_rules=item["hard_rules"])
        if matrix_compilation is not None:
            coverage['matrix_compilation'] = matrix_compilation
            coverage['compiled_matrix_rules'] = [r for r in rules.rules if r.get('compiled_matrix')]
        if footprint_vias is not None:coverage['footprint_vias']=footprint_vias
        if footprint_regions is not None:
            coverage['footprint_regions'] = footprint_regions
        if thermal_spokes is not None:
            coverage["thermal_spoke_compatibility"] = thermal_spokes
        if mask_artwork is not None:
            coverage["literal_mask_artwork"] = mask_artwork
        coverage["fixed_via_lands"] = via_lands
        if band_report is not None:
            coverage["regional_edge_bands"] = band_report
        if track_comparison is not None:
            coverage["ordinary_track_comparison"] = track_comparison
        if copper_comparison is not None:
            coverage["ordinary_copper_comparison"] = copper_comparison
        if length_model is not None:
            coverage["differential_length_model"] = length_model
        if slot_report is not None:
            coverage["circular_slot_clearance"] = slot_report
        if via_slot_report is not None:
            coverage['via_slot_clearance'] = via_slot_report
        if pad_edge_report is not None:
            coverage['pad_edge_clearance'] = pad_edge_report
        if rect_slot_report is not None:
            coverage['rectangular_slot_clearance'] = rect_slot_report
        if boundary_report and (boundary_report['applied'] or boundary_report['blocked']):
            coverage['source_boundary_references']=boundary_report
        if scoped_coverage is not None:
            coverage["scoped_application"] = scoped_coverage
        if rule_adaptations:
            coverage["source_adaptations"] = rule_adaptations
        if gui_rules and rule_text is not None:
            try:
                rule_text, coverage["graphical_editor"] = render_graphical_rules(
                    rules.rules, coverage, evidence.objects, shadow=shadow)
            except Epro2Error as error:
                coverage["graphical_editor_error"] = str(error)
                write_coverage(folder, coverage)
                raise
        write_coverage(folder, coverage)
        # 用公共写出入口生成原理图、PCB、项目库和项目设置，随后写出转换证据。
        write_project_files(folder, sheets, sym, settings, board=board, footprints=footprints)
        _save(folder / "net-rename-map.json", net_map)
        _save(folder / "source-topology.json", topology)
        if rule_text is not None:
            write_custom_rules(folder, rule_text)
        report = {**evidence.report(), "placement": placement, "outline": evidence.outline}
        _save(folder / "object-coverage.json", report)
        if gui_rules:
            apply_rule_layout(folder, coverage, shadow=shadow)
        if footprint_vias is not None:
            # 在规则布局完成后精简封装内过孔的条件表达式，并记录化简结果。
            from ..conversion.rules.condition_compile import compact_rendered
            rule_path=folder/'project.kicad_dru'
            compacted,coverage['condition_compilation']=compact_rendered(rule_path.read_text(encoding='utf8'),rules.rules,board=board)
            write_custom_rules(folder, compacted)
            write_coverage(folder,coverage)
        # 使用最终写出的规则文件生成追溯报告，使报告对应实际交付的规则。
        if shadow is not None:
            from ..audit.shadow_ir import write_report
            if not gui_rules:
                for row in rules.rules:
                    shadow.record_block(row["name"], [row])
            final_rules = (folder / "project.kicad_dru").read_text(encoding="utf8")
            trace = shadow.report(final_rules, design.snapshot.sha256, design.snapshot.member)
            # The v1 graph owns its surviving records. Release the source lookup
            # indexes and candidate rows before validating and writing the sidecars.
            del shadow
            write_report(folder, trace)
        write_launcher(folder, cli,maximum_threads=native_threads)
        return topology, evidence.incomplete
    # 写出阶段出错时保存已收集的对象级诊断，供外层记录失败。
    except (ValueError, TypeError, KeyError, IndexError, OSError):
        _save(folder / "object-coverage.json", evidence.report())
        raise


# 在交付目录原地执行原生回读，用 PCB 备份保护 Python 的写出结果。
def _native_board(entry, runner, project, topology, *, drc_before_save=False):
    native, details = entry["native_readback"], {}
    board = project / "project.kicad_pcb"
    backup = runner.work / "python-written.kicad_pcb"
    backup_ready = False
    keep_refill = False
    try:
        runner.work.mkdir(parents=True, exist_ok=True)
        shutil.copy2(board, backup)
        backup_ready = True
        readback(runner, project, topology, report=details, drc_before_save=drc_before_save)
        if details.get("release_blocker"):
            raise Epro2Error(details["release_blocker"])
        native["pcb"] = "PASSED"
        # 板回读通过且原理图验证通过后，才保留 KiCad 重铺和保存的结果。
        keep_refill = native["schematic"] == "PASSED"
    except Exception as error:
        native.update(pcb="FAILED", error=str(error))
        details["error"] = str(error)
    finally:
        if not keep_refill:
            try:
                if backup_ready:
                    backup.replace(board)
                native["retained_board"] = str(board)
            except OSError as error:
                native.update(pcb="FAILED", rollback_error=str(error), original_board_backup=str(backup))
                details.update(rollback_error=str(error), original_board_backup=str(backup))
                entry["write"] = {"status": "FAILED"}
        # 原生回读结果与 DRC 结果分别登记，便于区分保存保真和规则违规。
        audit = runner.work / "readback.json"
        _save(audit, details)
        entry["independent_readback"] = str(audit)
        if "source_partition" in details:
            native["electrical"] = details["source_partition"]["status"]
        if "roundtrip_object_audit" in details:
            native["geometry"] = "FAILED" if details["roundtrip_object_audit"]["differences"] else "PASSED"
        entry["drc"] = {"status": details.get("drc_status", "NOT_RUN")}
        if "drc_protocol" in details:
            entry["drc"]["protocol"] = details["drc_protocol"]
        if "drc" in details:
            entry["drc"].update(counts=details["drc"], parity=details["parity"],
                                unconnected_items=details["unconnected_items"])


# 仅原理图模式复用原生导出的 XML 网表，核对源引脚的同网分组。
def _schematic_electrical(project, topology, native):
    from ..verify.epro2_readback import source_partition, xml_endpoints
    folder = project / "schematic-audit"
    ends, _ = xml_endpoints(folder / "reopened.xml")
    partition = source_partition(topology["pins"], ends)
    _save(folder / "source-partition.json", partition)
    native.update(electrical=partition["status"], report=str(folder / "source-partition.json"))
    if partition["status"] == "FAILED":
        native.update(schematic="FAILED", error="Reopened schematic netlist differs from source connectivity")


# 处理一个选定设计的写出、资源校验、可选 3D 绑定和原生验证。
def _write_selected(catalog, row, entry, project, cli, work, *, schematic_only, gui_rules,
                    verify, native_threads, native_cache, identity, import_3d, selected_step, drc_before_save,
                    shadow_rule_ir=False):
    from ..conversion.schematic.enhancements.integration import apply as enhance_schematic
    start = perf_counter()
    design = catalog.resolve(row)
    project.mkdir()
    if schematic_only:
        from ..conversion.schematic.schematic_only import write_schematic
        topology, partial = write_schematic(design, project)
    else:
        topology, partial = write_design(design, project, gui_rules=gui_rules, cli=cli, native_threads=native_threads,
                                         shadow_ir=shadow_rule_ir)
        entry.update(precision_profile=read_profile(project), pcb_launcher=str(project / "打开PCB_高精度.cmd"),
                     drc_launcher=str(project / "检查DRC_高精度.cmd"))
    times = entry["seconds"]
    times["write"] = perf_counter() - start
    native = entry["native_readback"]
    runner = None
    # 验证请求启用时先确认 KiCad 发行版身份，再运行原生回读。
    if verify:
        start = perf_counter()
        try:
            candidate = KiCadRunner(cli, work, maximum_threads=native_threads, evidence_cache=native_cache,
                                    identity=identity)
            native["runtime"] = candidate.verify_runtime(project)
            runner = candidate
        except Exception as error:
            native.update(status="FAILED", error=str(error))
        times["runtime_identity"] = perf_counter() - start
    start = perf_counter()
    # 应用原理图修复。完整工程另尝试用原生网表同步有明确源证据的 NC 焊盘。
    repair = enhance_schematic(design, project, cli, verify=runner is not None)
    if not schematic_only:
        from ..conversion.pcb.epro2_no_connect import synchronize
        nc_runner = runner or KiCadRunner(cli, work, maximum_threads=native_threads, identity=identity)
        entry["no_connect_pads"] = synchronize(design, project, topology, nc_runner, repair)
        partial = partial or entry["no_connect_pads"]["status"] == "PARTIAL"
    native["schematic"] = repair["native_status"] if runner is not None else ("NOT_RUN" if verify else "SKIPPED")
    if repair.get("native_error"):
        native["schematic_error"] = repair["native_error"]
    entry["schematic_repair"] = {"status": repair["status"], "native_verified": repair["native_verified"],
                                 "report": str(project / "schematic-repair-report.json")}
    if repair.get("error"):
        entry["schematic_repair"]["error"] = repair["error"]
    entry["source_coverage"] = {"status": "PARTIAL" if partial or repair["status"] != "COMPLETE" else "COMPLETE",
                                "object_mapping": "PARTIAL" if partial else "COMPLETE", "schematic": repair["status"],
                                "report": str(project / "object-coverage.json")}
    # 检查本地资源和相对引用，确认工程文件写出状态。
    entry["closure"] = project_closure(project, schematic_only=schematic_only, require_electrical_content=False)
    entry.update(write={"status": "WRITTEN"}, project=str(project / "project.kicad_pro"))
    times["schematic_repair_and_closure"] = perf_counter() - start

    # 写出后的板可绑定 STEP，绑定结果和基本工程写出状态分别记录。
    if not schematic_only and import_3d:
        from ..conversion.models3d.integration import apply as bind_models, missing_assembly
        start = perf_counter()
        report_path = project / "binding-report.json"
        try:
            report = (bind_models(design, project, selected_step, work) if selected_step
                      else missing_assembly(design, report_path))
            entry["models3d"] = {"status": report["status"], **report["summary"], "report": str(report_path)}
            if "library_binding" in report:
                entry["models3d"]["library"] = report["library_binding"]
        except Exception as error:
            entry["models3d"] = {"status": "FAILED", "error": str(error)}
            if not report_path.exists():
                _save(report_path, entry["models3d"])
            entry["models3d"]["report"] = str(report_path)
        times["models3d"] = perf_counter() - start
    if runner is not None:
        start = perf_counter()
        if not schematic_only:
            _native_board(entry, runner, project, topology, drc_before_save=drc_before_save)
        elif native["schematic"] == "PASSED":
            try:
                _schematic_electrical(project, topology, native)
            except Exception as error:
                native.update(schematic="FAILED", error=str(error))
        native["status"] = ("PASSED" if native["schematic"] == "PASSED"
                            and (schematic_only or native["pcb"] == "PASSED") else "FAILED")
        times["native_readback"] = perf_counter() - start
    # 按最终交付状态计算工程资产哈希，包含已保留的重铺和模型绑定。
    entry["assets_sha256"] = asset_hashes(project)


# 公共转换入口。为一次请求解析一个归档，并逐个处理选中的设计。
def convert_direct(source, output, cli, *, selection=None, verify=True, keep_work=True, gui_rules=True,
                   native_threads=1, native_cache=None, step=None, import_3d=True, schematic_only=False, drc_before_save=False,
                   identity=None, receipt=None, shadow_rule_ir=False):
    from ..conversion.models3d.integration import select_step
    source, output, cli = Path(source).resolve(), Path(output).resolve(), Path(cli).resolve()
    try:
        # 要求输出目录为新目录或空目录，并尽早保留本次运行的汇总文件。
        summary_path = reserve_summary(output, "summary.json", empty=True)
    except OSError as error:
        if receipt is not None:
            receipt.update(status="FAILED", error=str(error))
        print(str(error), file=sys.stderr)
        return 1
    if receipt is not None:
        receipt["summary"] = str(summary_path)
    summary = {"schema": "jlc2kicad-tool-direct/v2", "tool_version": __version__, "source": str(source),
               "source_format": "epro2", "writer": "Python direct", "kicad_cli": str(cli), "designs": [],
               "mode": "schematic" if schematic_only else "board", "native_threads": native_threads}
    start = perf_counter()
    try:
        if step and (schematic_only or not import_3d):
            raise Epro2Error("Explicit STEP requires PCB conversion with 3D enabled")
        if shadow_rule_ir and schematic_only:
            raise Epro2Error("Shadow Rule IR requires PCB conversion")
        # 统一读取有效记录并建立设计目录，所有选定设计共用这次解析结果。
        catalog = DesignCatalog(read_epro2(source, effective=True))
        summary.update(source_sha256=catalog.snapshot.sha256, association_diagnostics=catalog.diagnostics,
                       source_parse_seconds=perf_counter() - start)
        selected = catalog.select(selection, schematic_only=schematic_only)
        selected_step = select_step(source, step) if import_3d and not schematic_only else None
        # 多板归档绑定单份 STEP 时，必须显式选择一个板和对应的 STEP。
        if selected_step and len(catalog.boards) > 1 and (len(selected) != 1 or not step):
            raise Epro2Error("One assembly STEP cannot identify multiple BOARDs; use convert --design … --step …")
    except (ValueError, OSError) as error:
        summary.update(status="FAILED", error=str(error), written=0)
        if receipt is not None:
            receipt.update(status="FAILED", error=str(error))
        _save(summary_path, summary)
        print(str(error), file=sys.stderr)
        return 1
    identity = {} if identity is None else identity
    # 每个设计使用独立工程目录和工作目录，写出、覆盖、回读、DRC 和 3D 状态分别记录。
    for row in selected:
        name = f"{row['index']:03d}_" + safe_name(row["name"])
        project, work = output / name, output / "_work" / name
        native_default = "NOT_RUN" if verify else "SKIPPED"
        entry = {"name": name, "source_board": row["board_id"], "source_pcb": row.get("pcb_id"),
                 "source_schematic": row["schematic_id"], "write": {"status": "FAILED"},
                 "source_coverage": {"status": "NOT_RUN"},
                 "native_readback": {"status": native_default, "schematic": native_default,
                                     "pcb": "NOT_APPLICABLE" if schematic_only else native_default},
                 "drc": {"status": "NOT_APPLICABLE" if schematic_only else native_default},
                 "models3d": {"status": "NOT_APPLICABLE" if schematic_only else
                              "NOT_REQUESTED" if not import_3d else "NOT_RUN"}, "seconds": {}}
        summary["designs"].append(entry)
        try:
            _write_selected(catalog, row, entry, project, cli, work, schematic_only=schematic_only,
                            gui_rules=gui_rules, verify=verify, native_threads=native_threads,
                            native_cache=native_cache, identity=identity, import_3d=import_3d, selected_step=selected_step,
                            drc_before_save=drc_before_save, shadow_rule_ir=shadow_rule_ir)
        except Exception as error:
            work.mkdir(parents=True, exist_ok=True)
            (work / "error.log").write_text(format_exc(), encoding="utf-8")
            entry["error"] = str(error)
        entry["status"] = entry["write"]["status"]
        # 按选项清理成功设计的工作文件，先把最终回读与 DRC 证据移入交付工程。
        if (not keep_work and work.is_dir() and entry["status"] == "WRITTEN" and "error" not in entry
                and entry["native_readback"]["status"] != "FAILED" and entry["models3d"]["status"] != "FAILED"):
            try:
                if "independent_readback" in entry:
                    evidence = project / "validation"
                    evidence.mkdir(exist_ok=True)
                    for filename in ("drc-refill-save.json", "drc-reopened.json", "readback.json"):
                        existing = work / filename
                        if existing.is_file():
                            existing.replace(evidence / filename)
                    entry["independent_readback"] = str(evidence / "readback.json")
                shutil.rmtree(work)
            except OSError as error:
                entry["cleanup_error"] = str(error)
        print(f"[{name}] {entry['status']} / native {entry['native_readback']['status']} / 3D {entry['models3d']['status']}", flush=True)
    scratch = output / "_work"
    if not keep_work and scratch.is_dir():
        try:
            if not any(scratch.iterdir()):
                scratch.rmdir()
        except OSError as error:
            summary["cleanup_error"] = str(error)
    # 退出码由请求的设计是否成功写出决定，原生验证及 DRC 结论见汇总分项。
    written = sum(entry["status"] == "WRITTEN" for entry in summary["designs"])
    summary.update(written=written, requested=len(selected), seconds=perf_counter() - start,
                   status="WRITTEN" if written == len(selected) else "PARTIALLY_WRITTEN" if written else "FAILED")
    _save(summary_path, summary)
    if receipt is not None:
        receipt["status"] = summary["status"]
    return int(written != len(selected))
