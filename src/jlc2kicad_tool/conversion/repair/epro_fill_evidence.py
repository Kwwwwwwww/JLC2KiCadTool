"""Manufacturing/geometry proofs for fixed-FILL transaction findings."""
from pathlib import Path
import json,importlib.util,hashlib
from collections import defaultdict
from zipfile import ZipFile
from shapely import affinity,from_wkb,to_wkb
from shapely.geometry import box,Point
from shapely.ops import unary_union
from ...kicad.kicad_document import nodes,one,value,read,walk
from ...verify.epro_copper_audit import polygon,copper_shapes
from .epro_regions import registration

def both_endpoints_covered(graphic,start,end):
    return graphic.covers(Point(start)) and graphic.covers(Point(end))

def window_proof(window,source_mask,source_copper):
    local=box(*window.bounds).buffer(.001)
    xor=window.symmetric_difference(source_mask.intersection(local)).area
    exposed=window.intersection(source_mask).intersection(source_copper).area
    return dict(verified=xor<=.01 and exposed>0,local_xor_mm2=xor,source_exposed_copper_mm2=exposed,
                bounds_mm=list(local.bounds),criterion='local XOR <= 0.01 mm2 and positive source exposed copper')

def source_geometries(source,output,extensions):
    """Use the existing core Gerber parser unchanged, never a replacement parser."""
    parser_path=Path(__file__).resolve().parents[2]/'kicad'/'gerber_geometry.py'
    if not parser_path.is_file():raise ValueError('existing_core_Gerber_parser_unavailable')
    spec=importlib.util.spec_from_file_location('core_gerber_geometry_evidence',parser_path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    manifest=source.parent/'制造文件对应.json';mapping=json.loads(manifest.read_text(encoding='utf-8-sig'))
    archive=(manifest.parent/mapping[source.name]).resolve()
    batch=next((p for p in [output,*output.parents] if p.name.startswith('batch_') and p.name.endswith('_V2')),output)
    cache=batch/'manufacturing-evidence-cache';cache.mkdir(exist_ok=True)
    result={};metadata={}
    with ZipFile(archive) as z:
        for ext in extensions:
            names=[n for n in z.namelist() if Path(n).suffix.upper()=='.'+ext]
            if len(names)!=1:raise ValueError('source_Gerber_layer_not_unique:'+ext)
            data=z.read(names[0]);signature=hashlib.sha256(data).hexdigest();path=cache/(signature+'.'+ext)
            path.write_bytes(data);gp=cache/(signature+'.wkb');mp=cache/(signature+'.json')
            if gp.exists() and mp.exists():g=from_wkb(gp.read_bytes());m=json.loads(mp.read_text())
            else:
                g,m=module.build_geometry(path,.000025);gp.write_bytes(to_wkb(g));mp.write_text(json.dumps(m),encoding='utf8')
            result[ext]=g;metadata[ext]={'member':names[0],'sha256':signature,'parser':m}
    return result,metadata

def fill_evidence(source,rows,board,actions,output):
    geos,meta=source_geometries(source,output,['GTS','GBS','GTL','GBL','GTO','GBO'])
    shift=registration(rows,board)
    transform=lambda g:affinity.affine_transform(g,[1,0,0,-1,-shift[0],shift[1]])
    shapes,diagnostics=copper_shapes(board);masks={};exposed=[]
    for a in actions:
        if a['layer'] not in ('F.Mask','B.Mask'):continue
        ext,cu=('GTS','GTL') if a['layer']=='F.Mask' else ('GBS','GBL');layer='F.Cu' if ext=='GTS' else 'B.Cu'
        board_window=polygon(a['graphic']);window=transform(board_window);proof=window_proof(window,geos[ext],geos[cu]);nets=defaultdict(list)
        for s in shapes:
            if s['layer']!=layer or not s['net']:continue
            if not s['geometry'].intersects(board_window):continue
            part=transform(s['geometry']).intersection(window)
            if part.is_empty or part.area==0:continue
            nets[s['net']].append(part)
            exposed.append(dict(mask_uuid=a['graphic_uuid'],uuid=s['uuid'],net=s['net'],kind=s['kind'],
                target_exposed_mm2=part.area,source_exposed_mm2=part.intersection(geos[ext]).intersection(geos[cu]).area,
                bounds_mm=list(part.bounds)))
        proof.update(source_record=a['source_record'] if 'source_record' in a else a.get('source_id'),target_graphic_uuid=a['graphic_uuid'],
            source_mask=meta[ext],source_copper=meta[cu],net_exposure=[dict(net=n,target_mm2=unary_union(parts).area,
                source_mm2=unary_union(parts).intersection(geos[ext]).intersection(geos[cu]).area) for n,parts in sorted(nets.items())])
        masks[a['graphic_uuid']]=proof
    return {'masks':masks,'exposed_objects':exposed,'copper_geometry_diagnostics':diagnostics,'registration_mm':shift},geos,meta

def classify_fill_findings(source, rows, output, actions, before, after, cells, executable,
                           *, artifact_stem='fixed-fill', additional_proof=None):
    from ...native.backend import run_kicad
    from ...verify.epro_acceptance import acceptance_policy, policy_proof
    from ..rules.epro_matrix import source_rule_regression
    from .epro_repair import save

    policy = acceptance_policy(source, output)
    board = read(output/'project.kicad_pcb')
    report = source_rule_regression(before, after, cells)
    accepted, unexplained, samples = [], [], []
    evidence = {'masks':{}, 'exposed_objects':[], 'diagnostics':list(policy['diagnostics'])}
    shapes = {str(value(n,'uuid')):n for n in walk(board) if n and value(n,'uuid')}
    geos, meta, target_geos, target_meta = {}, {}, {}, {}
    silk_exposure = None
    types = {x['violation']['type'] for x in report['unexplained_new_violations']}
    if types & {'silk_over_copper','solder_mask_bridge'}:
        try:
            source_evidence, geos, meta = fill_evidence(source,rows,board,actions,output)
            evidence.update(source_evidence)
        except (OSError, KeyError, ValueError, TypeError) as exc:
            evidence['diagnostics'].append({'code':'manufacturing_evidence_unavailable','reason':str(exc)})
        if geos and 'silk_over_copper' in types:
            try:
                target_folder = output/(artifact_stem+'-evidence-gerbers')
                target_folder.mkdir(exist_ok=True)
                command = run_kicad(executable, ['pcb','export','gerbers','--layers','F.Mask,F.SilkS','-o',
                                   str(target_folder)+'/',str(output/'project.kicad_pcb')], output,
                                   output/'.kicad_runtime', 300)
                if command.exit_code:
                    raise ValueError('target_mask_silk_export_failed')
                spec=importlib.util.spec_from_file_location('core_gerber_geometry_target',Path(__file__).resolve().parents[2]/'kicad'/'gerber_geometry.py')
                module=importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                shift = evidence['registration_mm']
                for ext in ('GTO','GTS'):
                    paths = [p for p in target_folder.iterdir() if p.suffix.upper()=='.'+ext]
                    if len(paths)!=1:
                        raise ValueError('target_Gerber_layer_not_unique:'+ext)
                    target_geos[ext],target_meta[ext] = module.build_geometry(paths[0],.000025,-shift[0],shift[1])
                silk_exposure = geos['GTO'].intersection(geos['GTS']).intersection(geos['GTL'])
            except (OSError, KeyError, ValueError, TypeError) as exc:
                evidence['diagnostics'].append({'code':'silk_local_measurement_unavailable','reason':str(exc)})

    for finding in report['unexplained_new_violations']:
        v = finding['violation']
        ids = [i['uuid'] for i in v.get('items',[])]
        proof = None
        if v['type']=='solder_mask_bridge':
            matches = [evidence['masks'][u] for u in ids if u in evidence['masks']]
            if (not evidence.get('copper_geometry_diagnostics') and len(matches)==1 and matches[0]['verified']
                    and len(matches[0]['net_exposure'])>=2 and all(n['source_mm2']>0 for n in matches[0]['net_exposure'])):
                proof = policy_proof(policy,v,'matching_source_opening_exposes_multiple_source_nets',matches[0])
        elif v['type']=='track_dangling' and len(ids)==1:
            obj = shapes.get(ids[0])
            hits = []
            if obj and str(obj[0]) in ('segment','arc'):
                for item in actions:
                    if (item['layer']==value(obj,'layer') and item['net']==str(value(obj,'net'))
                            and both_endpoints_covered(polygon(item['graphic']),one(obj,'start')[1:3],one(obj,'end')[1:3])):
                        hits.append(item)
            if len(hits)==1:
                proof = policy_proof(policy,v,'both_endpoints_in_one_fixed_source_copper_graphic',
                    {'track':ids[0],'start':one(obj,'start')[1:3],'end':one(obj,'end')[1:3],
                     'source_fill':hits[0],'source_code':'KiCad 10.0.6 connectivity/connectivity_data.cpp:780'})
        elif v['type']=='silk_over_copper':
            proof = policy_proof(policy,v,'check_type',{'source_policy':policy['global_policy'],'items':v['items']})
            if silk_exposure is not None:
                for item in v['items']:
                    pos = item.get('pos')
                    if not pos:
                        continue
                    x, y = pos['x']-shift[0], shift[1]-pos['y']
                    local = box(x-.5,y-.5,x+.5,y+.5)
                    overlap = silk_exposure.intersection(local).area
                    if overlap<=0:
                        continue
                    xor = sum(geos[k].intersection(local).symmetric_difference(target_geos[k].intersection(local)).area
                              for k in ('GTO','GTS'))
                    sample = {'violation':v,'bounds_mm':list(local.bounds),'source_silk_on_exposed_copper_mm2':overlap,
                              'mask_plus_silk_local_xor_mm2':xor,'confirmed':xor<=.01,'target_files':target_meta,
                              'source_files':{k:meta[k] for k in ('GTO','GTS','GTL')}}
                    samples.append(sample)
                    if xor<=.01:
                        proof = policy_proof(policy,v,'matching_local_silk_and_mask_exposure',sample)
                    elif proof:
                        proof['evidence']['manufacturing_sample'] = sample
                    break
        if not proof and additional_proof:
            proof = additional_proof(policy,finding['category'],v)
        if proof and proof.get('verified') is True and (proof.get('classification')!='SOURCE_RECORD_FAITHFUL' or v['severity']=='warning'):
            accepted.append({**finding,**proof})
        else:
            unexplained.append(finding)

    evidence['silk_source_samples'] = samples
    report_file = artifact_stem+'-manufacturing-evidence.json'
    save(output/report_file,evidence)
    (output/(artifact_stem+'-exposed-objects.jsonl')).write_text(
        ''.join(json.dumps(e,ensure_ascii=False)+'\n' for e in evidence['exposed_objects']),encoding='utf8')
    report.update(status='error' if unexplained else 'success',classified_new_findings=accepted,
                  unexplained_new_violations=unexplained,silk_source_sample_count=len(samples),evidence_report=report_file)
    return report
