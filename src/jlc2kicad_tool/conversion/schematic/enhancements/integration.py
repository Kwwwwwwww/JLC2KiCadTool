"""Apply source-checked repairs to a freshly generated project, then validate."""
from copy import deepcopy
import json
from pathlib import Path
from .layout import read,render,nodes,value,uid,view_profile
from .worksheet import configure_project
from .source_fidelity import associate,source_ledger,verdicts
from .source_semantics_repair import repair_source_page,source_transform,unresolved_graphics
from .embedded_images import restore_images,image_signature,verify_rendered_images
from .frame_instances import repair_frames,sync_frame_library,frame_geometry_signature
from .graphic_styles import repair_page_styles
from .effective_attributes import repair_attributes
from .pin_display import repair_pin_display,pin_display_signature
from .native_checks import (Native,page_files,export_pages,measure_page,expand_to_ink,
    display_signature,normalize_display,preserve_electrical_values,net_signature,schematic_copy)

def save(path,data):
    path.write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')

def _verify_pages(native, folder, audit, before_net, report):
    drawings=export_pages(native,folder,'ink-before');measurements={}
    for iteration in range(4):
        changed=False
        for filename,svg in drawings.items():
            file=folder/filename;doc=read(file);m=measure_page(doc,svg);measurements[filename]=m
            if iteration<3:
                delta=expand_to_ink(doc,m)
                if delta['changed']:
                    changed=True;file.write_text(render(doc)+'\n',encoding='utf-8')
        if not changed:break
        drawings=export_pages(native,folder,f'ink-adjusted-{iteration}')
    report['checks']['all_visible_native_ink_inside_paper']=all(m['all_ink_inside'] for m in measurements.values())
    report['checks']['native_image_geometry_and_pixels']=all(verify_rendered_images(read(folder/n),m) for n,m in measurements.items())
    report['checks']['bounds_netlist_unchanged']=before_net==net_signature(native.netlist(folder,'after'))
    original=(normalize_display(display_signature(folder)),image_signature(folder),frame_geometry_signature(folder),pin_display_signature(folder))
    reopened=audit/'reopened';schematic_copy(folder,reopened)
    native.invoke(['sch','upgrade','--force',reopened/'project.kicad_sch'],'save')
    actual=(normalize_display(display_signature(reopened)),image_signature(reopened),frame_geometry_signature(reopened),pin_display_signature(reopened))
    for k,a,b in zip(('display_semantics','image_pixels','frame_geometry','pin_display'),original,actual):
        report['checks']['native_save_reopen_'+k]=a==b
    report['checks']['native_save_reopen_netlist']=before_net==net_signature(native.netlist(reopened,'reopened'))
    saved={n:measure_page(read(reopened/n),svg) for n,svg in export_pages(native,reopened,'ink-reopened').items()}
    report['checks']['native_reopen_ink_inside_paper']=all(m['all_ink_inside'] for m in saved.values())
    report['checks']['native_reopen_image_geometry_and_pixels']=all(verify_rendered_images(read(reopened/n),m) for n,m in saved.items())
    report['checks']['native_physical_paper_size_unchanged']={n:m['paper_mm'] for n,m in saved.items()}=={n:m['paper_mm'] for n,m in measurements.items()}
    save(audit/'native-bounds.json',{'written':measurements,'reopened':saved})
    if not all(report['checks'].values()):raise ValueError('Schematic native/preservation check failed')


def apply(design,folder,cli,*,verify=True):
    folder=Path(folder);audit=folder/'schematic-audit';audit.mkdir()
    report={'status':'RUNNING','source_schematic':design.schematic.uuid,'checks':{},
            'merge_eligible':False,'native_verified':False,'pages':[]}
    path=folder/'schematic-repair-report.json'
    originals = {p: p.read_bytes() for p in [folder / "project.kicad_pro", folder / "project-easyedapro.kicad_sym",
                                              *folder.glob("*.kicad_sch")]}
    try:
        page_files(folder)
        _,matched=associate(design.snapshot,{f.name:read(f) for f in folder.glob('*.kicad_sch')},
                            {'schematic_id':design.schematic.uuid})
        report['checks']['source_association_valid']=True
        configure_project(folder/'project.kicad_pro')
        view_profile(folder,'project.kicad_sch',Path(cli).parent)
        native = None
        report["native_status"] = "SKIPPED"
        if verify:
            report["native_status"] = "FAILED"
            try:
                native = Native(audit, folder, cli)
                before_net = net_signature(native.netlist(folder, "before"))
            except Exception as error:
                report["native_error"] = str(error)
                native = None
        lib=read(folder/'project-easyedapro.kicad_sym');all_values=True
        for filename,page in matched.items():
            file=folder/filename;doc=read(file);before=deepcopy(doc)
            detail=repair_source_page(doc,page,design.docs)
            detail.update(file=filename,source_page=page.uuid)
            shift=source_transform(doc,page)
            detail['images']=restore_images(doc,page,design.docs,shift)
            detail['graphic_styles']=repair_page_styles(doc,page)
            detail['attributes']=repair_attributes(doc,page,shift)
            detail['pin_display']=repair_pin_display(doc,page,design.docs,lib)
            detail['frames']=repair_frames(doc,page,design.docs)
            sync_frame_library(doc,lib,detail['frames'])
            frames=[uid(page.uuid,'component',f['record']) for f in detail['frames'] if f.get('changed')]
            all_values &= preserve_electrical_values(before,doc,frames)
            file.write_text(render(doc)+'\n',encoding='utf-8');report['pages'].append(detail)
        (folder/'project-easyedapro.kicad_sym').write_text(render(lib)+'\n',encoding='utf-8')
        report['checks']['electrical_property_values_unchanged']=all_values
        coverage=json.loads((folder/'object-coverage.json').read_text(encoding='utf-8'))
        images={(r['source_page'],i['record']) for r in report['pages'] for i in r['images']['restored']}
        frames={(r['source_page'],f['record']):f for r in report['pages'] for f in r['frames']}
        ledger=source_ledger(list(matched.values()),design.docs,coverage,images,frames)
        save(audit/'source-object-ledger.json',ledger)
        save(audit/'unresolved-source-records.json',unresolved_graphics(list(matched.values()),design.docs,images))
        report['restored_images']=len(images)
        report['repaired_frames']=sum(f.get('changed',False) for f in frames.values())
        if not all_values:
            raise ValueError("Schematic repair changed electrical properties")
        if native is not None:
            try:
                _verify_pages(native, folder, audit, before_net, report)
                report.update(native_verified=True, native_status="PASSED")
            except Exception as error:
                report["native_error"] = str(error)
        report['verdicts']=verdicts(report['checks'],source_complete='failed' if any(ledger['status_counts'].get(k) for k in ('unsupported','partially_omitted')) else 'not_verified')
        # No independent source electrical oracle yet. Preserve the explicit
        # incomplete status even if all target roundtrip checks pass.
        report['status']='PARTIAL';report['source_object_status_counts']=ledger['status_counts']
        save(path,report)
        return report
    except Exception as exc:
        # An unsupported repair must leave the original editable design intact.
        for file, original in originals.items():
            if not file.exists() or file.read_bytes() != original:
                file.write_bytes(original)
        report.update(status="FAILED", error=str(exc), native_status="NOT_RUN", native_verified=False,
                      original_design_restored=True)
        save(path,report)
        return report
