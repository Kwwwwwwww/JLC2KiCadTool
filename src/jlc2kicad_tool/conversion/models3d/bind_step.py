"""Bind a source STEP assembly to KiCad board instances and project footprints."""
from __future__ import annotations
import argparse
from collections import Counter
import hashlib
from pathlib import Path
import shutil
import sys
from .core import Unsupported, insert_models, match_assembly_item, model_transform, sha256, verify_board_alignment, without_models_ast
from .source_adapter import source_components, read_target
from ...project.project_files import save_json


def complete_report(report, components, pairs, target_count, step_count):
    bound = {entry["source_id"] for entry in report["bindings"]}
    rejected = {entry["source_id"]: entry.get("reason") for entry in report["diagnostics"] if "source_id" in entry}
    unbound = []
    for component in components:
        if component.key in bound:
            continue
        if not component.raw["attributes"].get("3D Model"):
            reason = "NO_MODEL_IN_SOURCE"
        else:
            reason = "MODEL_REJECTED" if component.key in rejected else "NO_VERIFIED_STEP_MODEL"
        unbound.append({"source_id": component.key, "reference": component.ref,
                        "target_uuid": pairs[component.key], "reason": reason})
        if component.key in rejected:
            unbound[-1]["detail"] = rejected[component.key]
    reasons = Counter(row["reason"] for row in unbound)
    issues = Counter(row["code"] for row in report["diagnostics"])
    report["unbound"] = unbound
    report["summary"] = {"source_components": len(components), "target_footprints": target_count,
                         "step_instances": step_count, "bound": len(bound), "unique_models": len(report["models"]),
                         "unbound": len(unbound), "no_model_in_source": reasons["NO_MODEL_IN_SOURCE"],
                         "missing_declared_models": reasons["NO_VERIFIED_STEP_MODEL"],
                         "rejected_components": reasons["MODEL_REJECTED"],
                         "rejected_step_instances": issues["MODEL_NOT_BOUND"],
                         "rejected_library_groups": issues["LIBRARY_MODEL_NOT_BOUND"], "rejected": issues.total()}
    report["status"] = "PARTIAL" if issues or reasons["NO_VERIFIED_STEP_MODEL"] else "COMPLETE"


def assembly_candidates(assembly, components):
    candidates, claims = [], Counter()
    for item in assembly.items:
        evidence = {k: v for k, v in item.items() if k not in ("label", "part")}
        try:
            evidence["world_bbox_mm"] = assembly.world_bbox(item)
            match = match_assembly_item(item, components, set(), evidence["world_bbox_mm"])
            claims[match[0].key] += 1
        except Unsupported as error:
            match = str(error)
        candidates.append((item, evidence, match))
    return candidates, claims


def bind(design, board, step, out, report):
    from .cad_adapter import Assembly, inspect_export

    source = design.snapshot.path
    report.update(inputs={k: {"path": str(p), "sha256": digest} for k, p, digest in
                          (("source", source, design.snapshot.sha256), ("board", board, sha256(board)),
                           ("step", step, sha256(step)))}, bindings=[], diagnostics=[], models=[])
    original=board.read_text(encoding='utf-8-sig')
    components,source_info=source_components(design)
    targets,target_info=read_target(original)
    alignment=verify_board_alignment(components,targets)
    report.update(source=source_info,target=target_info,alignment=alignment)
    report['source_components']=[c.__dict__ for c in components]
    print('Source and target verified:',len(components),'components',flush=True)
    assembly=Assembly(step)
    report['assembly']={'components':len(assembly.items),'board':{k:v for k,v in assembly.board.items() if k not in ('label','part')},
                        'ignored_empty_layers':assembly.layers}
    source_thickness=assembly.board['bbox_mm'][5]-assembly.board['bbox_mm'][2]
    if abs(source_thickness-target_info['thickness_mm'])>.01:
        raise Unsupported('STEP and target board thickness conflict')
    models=out/'models';models.mkdir()
    bindings, cache = {}, {}
    candidates, claims = assembly_candidates(assembly, components)
    for index, (item, evidence, match) in enumerate(candidates, 1):
        c = None
        try:
            if isinstance(match, str):
                raise Unsupported(match)
            c, method = match
            if claims[c.key] != 1:
                raise Unsupported("Multiple verified STEP candidates target the same footprint")
            if c.ref in target_info['existing_models']:raise Unsupported('target already has a model')
            # Association above validates legitimate nonzero model-origin offsets.
            transform=model_transform(c,item['matrix'],assembly.board_top,tolerance=None)
            key=assembly.signature(item)
            if key not in cache:
                model_path=models/('model_'+hashlib.sha256(key.encode()).hexdigest()[:16]+'.step')
                before=assembly.stats(item)
                if before['solids']<=0 or before['volume_mm3']<=0:raise Unsupported('component has no positive-volume solid')
                try:
                    assembly.export(item,model_path)
                    after=inspect_export(model_path)
                    if before['solids']!=after['solids'] or abs(before['volume_mm3']-after['volume_mm3'])>max(1e-6,abs(before['volume_mm3'])*1e-7):
                        raise Unsupported('extracted STEP solid/volume roundtrip failed')
                    if max(abs(a-b) for a,b in zip(before['bbox_mm'],after['bbox_mm']))>1e-5:
                        raise Unsupported('extracted STEP local bounds changed')
                except Exception:
                    model_path.unlink(missing_ok=True)
                    raise
                cache[key]={'path':model_path.relative_to(out).as_posix(),'sha256':sha256(model_path),'before':before,'reopened':after}
                report['models'].append(cache[key])
            model=cache[key]
            transform['path']='${KIPRJMOD}/'+model['path']
            target_uuid=alignment['pairs'][c.key]
            bindings[target_uuid]=transform
            report['bindings'].append({'source_id':c.key,'reference':c.ref,'target_uuid':target_uuid,
                                       'method':method,'step':evidence,'model':transform,'model_sha256':model['sha256']})
        except Unsupported as e:
            diagnostic = {"code": "MODEL_NOT_BOUND", "reason": str(e), "step": evidence}
            if c is None:
                # A unique explicit label identifies the rejected candidate only.
                named = [part for part in components if part.ref == item["instance_name"]]
                if len(named) == 1:
                    c = named[0]
            if c is not None:
                diagnostic.update(source_id=c.key, reference=c.ref)
            report["diagnostics"].append(diagnostic)
        print(f'STEP {index}/{len(candidates)} · bound {len(bindings)}', flush=True)
    result=insert_models(original,bindings)
    if without_models_ast(original)!=without_models_ast(result):raise Unsupported('non-model PCB data changed')
    # Copy all project resources (schematics, local libraries, rules), excluding caches/locks.
    for entry in board.parent.iterdir():
        if entry==board or entry.name.startswith('.') or entry.suffix in ('.lck','.kicad_prl') or entry.name.startswith('~'):continue
        if entry.is_dir():
            if entry.name.endswith('.pretty'):shutil.copytree(entry,out/entry.name)
        elif entry.suffix in ('.kicad_pro','.kicad_sch','.kicad_sym','.kicad_dru') or entry.name in ('fp-lib-table','sym-lib-table'):
            shutil.copy2(entry,out/entry.name)
    output_board=out/board.name
    output_board.write_text(result,encoding='utf-8',newline='\n')
    from .library_binding import sync_libraries
    library_report=sync_libraries(out,report,output_board)
    report['library_binding']=library_report['summary']
    report['diagnostics'].extend({'code':'LIBRARY_MODEL_NOT_BOUND',**d} for d in library_report['diagnostics'])
    report['verification']={'non_model_ast_unchanged':True,'input_hashes_unchanged':all(sha256(Path(v['path']))==v['sha256'] for v in report['inputs'].values()),
                            'SOURCE_SEMANTICS_VERIFIED':'STEP rigid assembly placements and documented source model attribute roles; bounded top-side exporter profile',
                            'IMPLEMENTATION_VERIFIED':'model BREP export/reopen checks and independent unit tests; production pipeline records enabled KiCad checks separately in readback.json',
                            'CROSS_PROJECT_VERIFIED':False}
    if not report['verification']['input_hashes_unchanged']:
        raise Unsupported('input changed during conversion')
    complete_report(report, components, alignment["pairs"], len(targets), len(assembly.items))
    report["output_board"] = str(output_board)


def run(args):
    from ...source.epro2 import read_epro2
    from ...source.epro2_design import DesignCatalog

    source, board, step, out = (p.resolve() for p in (args.source, args.board, args.step, args.output))
    if any(p == out or out in p.parents for p in (source, board, step)) or board.parent in out.parents:
        raise Unsupported("output must be separate from input project")
    out.mkdir(parents=True, exist_ok=False)
    report = {}
    try:
        catalog = DesignCatalog(read_epro2(source, effective=True))
        choices = [row for row in catalog.boards if not args.pcb_id or args.pcb_id in row["pcb_ids"]]
        if len(choices) != 1:
            raise Unsupported("choose exactly one source PCB with --pcb-id")
        bind(catalog.resolve(choices[0]), board, step, out, report)
    except Exception as error:
        report.update(status="FAILED", failure=str(error))
        raise
    finally:
        save_json(out / "binding-report.json", report)
    return 0 if report["status"] == "COMPLETE" else 2


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source',type=Path,required=True,help='source .epro2')
    parser.add_argument('--board',type=Path,required=True,help='existing converted .kicad_pcb')
    parser.add_argument('--step',type=Path,required=True,help='EasyEDA assembly STEP')
    parser.add_argument('--output',type=Path,required=True,help='new separate output folder')
    parser.add_argument('--pcb-id')
    try:return run(parser.parse_args())
    except Exception as e:print(f'FAILED: {e}',file=sys.stderr);return 1

if __name__=='__main__':sys.exit(main())
