"""Source/manufacturing-proved circular MULTI FILL -> footprint NPTH mapping.

Limited to front-side footprints, unique component/graphic/drill associations,
single circles and the verified V2 flags. Noncircular slots remain untouched.
"""
from collections import Counter, defaultdict
from copy import deepcopy
from hashlib import sha256
import json
import math
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5
from zipfile import ZipFile
from ...kicad.kicad_document import S, nodes, one, value, prop, read, write
from .epro_regions import registration

BASIS='V2 footprint FILL layer 12, empty net, single CIRCLE plus uniquely matching source NON_PLATED drill'
DRILL_TOLERANCE_MM=.00001
NATIVE_TOLERANCE_MM=.000251


def _circle_graphics(fp,center,radius):
    hits=[]
    for shape in nodes(fp,'fp_poly'):
        if value(shape,'layer')!='Edge.Cuts':continue
        pts=one(shape,'pts')
        if not pts or len(pts)<9 or any(str(p[0])!='xy' or len(p)!=3 for p in pts[1:]):continue
        xy=[tuple(map(float,p[1:])) for p in pts[1:]]
        if xy[0]==xy[-1]:xy.pop()
        if len(xy)<8 or len(set(xy))!=len(xy):continue
        if any(abs(math.dist(q,center)-radius)>NATIVE_TOLERANCE_MM for q in xy):continue
        angles=[math.atan2(y-center[1],x-center[0]) for x,y in xy]
        gaps=[(b-a)%math.tau for a,b in zip(angles,angles[1:]+angles[:1])]
        reverse=[(a-b)%math.tau for a,b in zip(angles,angles[1:]+angles[:1])]
        if not any(all(0<d<math.pi for d in g) and abs(sum(g)-math.tau)<1e-8 for g in (gaps,reverse)):continue
        hits.append(shape)
    return hits


def plan_holes(rows,footprints,board,npth_drills):
    report={'schema':'jlc2kicad-source-holes/v1','actions':[],'diagnostics':[],
            'basis':BASIS,'source_semantics':'SOURCE_SEMANTICS_VERIFIED','cross_project_verified':False,
            'source_drill_tolerance_mm':DRILL_TOLERANCE_MM,'native_geometry_tolerance_mm':NATIVE_TOLERANCE_MM}
    try:shift=registration(rows,board)
    except ValueError as exc:
        report['diagnostics'].append({'reason':str(exc)});return report
    comps={r[1]:r for r in rows if r and r[0]=='COMPONENT'};attrs=defaultdict(dict);conflicts=set()
    for r in rows:
        if r[0]=='ATTR' and len(r)>8 and r[3] in comps:
            old=attrs[r[3]].get(r[7],r[8])
            if r[7] in ('Footprint','Designator') and old!=r[8]:conflicts.add(r[3])
            attrs[r[3]][r[7]]=r[8]
    references=Counter(a.get('Designator') for a in attrs.values());fps=defaultdict(list)
    for fp in nodes(board,'footprint'):fps[prop(fp,'Reference')].append(fp)
    for cid,c in comps.items():
        if cid in conflicts:
            report['diagnostics'].append({'source_component_id':cid,'reason':'conflicting_component_attributes'})
            continue
        ref=attrs[cid].get('Designator');fid=attrs[cid].get('Footprint');records=footprints.get(fid,[])
        for r in records:
            if not r or r[0]!='FILL' or len(r)<5 or r[4]!=12:continue
            evidence={'source_component_id':cid,'source_fill_id':r[1],'reference':ref,'source_footprint_id':fid,'source_record':r}
            try:
                if len(r)!=9 or r[2]!=0 or r[3] or r[6]!=0 or r[8]!=0 or len(r[7])!=1:
                    raise ValueError('unverified_multilayer_fill_flags_or_net')
                circle=r[7][0]
                if len(circle)!=4 or circle[0]!='CIRCLE' or not all(isinstance(x,(int,float)) and math.isfinite(x) for x in circle[1:]) or circle[3]<=0:
                    raise ValueError('only_single_finite_circle_supported; preserve possible slots')
                if references[ref]!=1 or len(fps[ref])!=1:raise ValueError('component_not_unique')
                fp=fps[ref][0]
                if c[3]!=1 or value(fp,'layer')!='F.Cu':raise ValueError('backside_transform_unverified')
                canvas=[x for x in records if x[0]=='CANVAS']
                if len(canvas)!=1:raise ValueError('source_canvas_not_unique')
                if len(canvas[0])<4 or canvas[0][3]!='mil' or not all(isinstance(v,(int,float)) and math.isfinite(v) for v in canvas[0][1:3]):
                    raise ValueError('source_canvas_units_or_origin_unverified')
                at=one(fp,'at');rot=float(c[6]);target_rot=float(at[3]) if len(at)>3 else 0
                if abs((target_rot-rot+180)%360-180)>1e-6:raise ValueError('component_rotation_mismatch')
                if max(abs(at[1]-(c[4]*.0254+shift[0])),abs(at[2]-(-c[5]*.0254+shift[1])))>NATIVE_TOLERANCE_MM:
                    raise ValueError('component_position_mismatch')
                lx=(circle[1]-canvas[0][1])*.0254;ly=(circle[2]-canvas[0][2])*.0254
                a=math.radians(rot);gx=c[4]*.0254+lx*math.cos(a)-ly*math.sin(a);gy=c[5]*.0254+lx*math.sin(a)+ly*math.cos(a)
                diameter=circle[3]*.0508;local=[round(lx,6),round(-ly,6)]
                drills=[(i,d) for i,d in enumerate(npth_drills) if d.get('plated') is False and
                        math.dist((gx,gy),(d['x'],d['y']))<=DRILL_TOLERANCE_MM and abs(d['diameter']-diameter)<=DRILL_TOLERANCE_MM]
                if len(drills)!=1:raise ValueError('source_NPTH_missing_or_ambiguous')
                shapes=_circle_graphics(fp,(lx,-ly),diameter/2)
                if len(shapes)!=1 or not value(shapes[0],'uuid'):raise ValueError('imported_circle_graphic_missing_or_ambiguous')
                shape=shapes[0];uid=str(uuid5(NAMESPACE_URL,'epro-npth:'+str(value(fp,'uuid'))+':'+cid+':'+r[1]));size=round(diameter,6)
                # KiCad pad file angle includes parent rotation, unlike local XY.
                # 10.0.6 library parity compares GetFPRelativeOrientation().
                pad=[S('pad'),'',S('np_thru_hole'),S('circle'),[S('at'),*local,target_rot],[S('size'),size,size],
                     [S('drill'),size],[S('layers'),'*.Cu'],[S('uuid'),uid]]
                evidence.update(footprint_uuid=str(value(fp,'uuid')),footprint_library_id=str(fp[1]),
                    graphic_uuid=str(value(shape,'uuid')),graphic_before=deepcopy(shape),pad_uuid=uid,pad=pad,
                    source_global_mm=[gx,gy],local_mm=local,diameter_mm=size,
                    drill_index=drills[0][0],source_drill=drills[0][1],source_drill_position_error_mm=math.dist((gx,gy),(drills[0][1]['x'],drills[0][1]['y'])))
                report['actions'].append(evidence)
                evidence['mask_policy']='no opening by default; require manufacturing check when masks are available'
            except (ValueError,KeyError,IndexError,TypeError) as exc:
                report['diagnostics'].append({**evidence,'reason':str(exc)})
    for field in ('graphic_uuid','drill_index'):
        counts=Counter(a[field] for a in report['actions']);bad={v for v,n in counts.items() if n>1}
        for a in report['actions']:
            if a[field] in bad:report['diagnostics'].append({**a,'reason':'multiple_source_objects_share_'+field})
        report['actions']=[a for a in report['actions'] if a[field] not in bad]
    return report


def apply_holes(board,actions):
    fps={str(value(f,'uuid')):f for f in nodes(board,'footprint')};prepared=[]
    for a in actions:
        fp=fps[a['footprint_uuid']];hits=[g for g in nodes(fp,'fp_poly') if str(value(g,'uuid'))==a['graphic_uuid']]
        if len(hits)!=1 or hits[0]!=a['graphic_before'] or any(str(value(p,'uuid'))==a['pad_uuid'] for p in nodes(fp,'pad')):
            raise ValueError('Stale source-hole graphic/pad identity')
        prepared.append((fp,hits[0],a['pad']))
    for fp,shape,pad in prepared:fp.remove(shape);fp.append(deepcopy(pad))


def source_manufacturing_holes(source):
    # Reuse the same installed offline parser, including its dependency discovery.
    try:from gerbonara import ExcellonFile,MM
    except ModuleNotFoundError:
        import sys
        bundled=Path(sys.executable).resolve().parent.parent/'vendor'
        if not (bundled/'gerbonara/__init__.py').is_file():raise
        sys.path.append(str(bundled));from gerbonara import ExcellonFile,MM
    from gerbonara.graphic_objects import Flash
    manifest=source.parent/'制造文件对应.json'
    if not manifest.is_file():raise ValueError('missing_explicit_manufacturing_manifest')
    mapping=json.loads(manifest.read_text(encoding='utf-8-sig'))
    if source.name not in mapping:raise ValueError('missing_source_manufacturing_mapping')
    archive=(manifest.parent/mapping[source.name]).resolve();holes=[];files=[]
    with ZipFile(archive) as z:
        for name in z.namelist():
            if Path(name).suffix.lower() not in ('.drl','.txt','.xln'):continue
            raw=z.read(name);text=raw.decode('utf-8-sig')
            if ';TYPE=NON_PLATED' not in text:continue
            parsed=ExcellonFile.from_string(text,filename=name,plated=False)
            for obj in parsed.objects:
                p=obj.converted(MM)
                if not isinstance(p,Flash):raise ValueError('source_NPTH_contains_unverified_slots')
                holes.append(dict(x=p.x,y=p.y,diameter=float(p.aperture.diameter),plated=False,member=name))
            files.append(dict(member=name,sha256=sha256(raw).hexdigest()))
    if not files:raise ValueError('no_explicit_NON_PLATED_drill_file')
    return holes,dict(manifest=str(manifest),archive=str(archive),archive_sha256=sha256(archive.read_bytes()).hexdigest(),files=files)


def prepare_library_changes(output,actions):
    """Match library geometry independently; never assume board/library UUIDs match."""
    grouped=defaultdict(list)
    for a in actions:
        library,name=a['footprint_library_id'].split(':',1)
        path=(output/(library+'.pretty')/(name+'.kicad_mod')).resolve()
        if not path.is_relative_to(output.resolve()):raise ValueError('footprint library path outside output')
        grouped[path].append(a)
    changes=[]
    for path,group in grouped.items():
        fp=read(path);original=path.read_bytes()
        for a in group:
            shapes=_circle_graphics(fp,a['local_mm'],a['diameter_mm']/2)
            if len(shapes)!=1:raise ValueError('library circle graphic missing or ambiguous')
            library_pad=deepcopy(a['pad']);at=one(fp,'at')
            one(library_pad,'at')[3]=float(at[3]) if at and len(at)>3 else 0
            fp.remove(shapes[0]);fp.append(library_pad)
        changes.append(dict(path=path,before=original,after=fp))
    return changes


def prove_mask_absent(center,diameter,dark_bounds):
    """Conservative bounding-box proof; overlap is unknown, never assumed clear."""
    x,y=center;r=diameter/2
    return all(b[1][0]<x-r or b[0][0]>x+r or b[1][1]<y-r or b[0][1]>y+r for b in dark_bounds)


def verify_source_masks(manufacturing,actions):
    from gerbonara import GerberFile,MM
    evidence=[]
    with ZipFile(manufacturing['archive']) as z:
        for ext in ('.GTS','.GBS'):
            names=[n for n in z.namelist() if Path(n).suffix.upper()==ext]
            if not names:
                evidence.append({'layer':ext,'status':'default_no_window','diagnostic':'source_mask_file_missing'});continue
            if len(names)!=1:raise ValueError('ambiguous_source_mask_file')
            raw=z.read(names[0]);gerber=GerberFile.from_string(raw.decode('utf-8-sig'),filename=names[0])
            bounds=[o.bounding_box(unit=MM) for o in gerber.objects if o.polarity_dark]
            for a in actions:
                proof=prove_mask_absent(a['source_global_mm'],a['diameter_mm'],bounds)
                item={'source_fill_id':a['source_fill_id'],'layer':ext,'member':names[0],
                    'sha256':sha256(raw).hexdigest(),'source_center_mm':a['source_global_mm'],
                    'diameter_mm':a['diameter_mm'],'all_dark_bounds_disjoint':proof}
                evidence.append(item)
                if not proof:raise ValueError('source_mask_opening_or_ambiguous_bounds_requires_exact_aperture_mapping')
    return evidence


def repair_source_holes(source,pcb_id,output,executable):
    from ...source.epro_net_audit import source_records
    from .epro_repair import save,transactional_stage,run_drc
    from ...native.check_determinism import capture
    audit={'schema':'jlc2kicad-source-holes/v1','actions':[],'diagnostics':[]}
    try:
        drills,manufacturing=source_manufacturing_holes(source)
        with ZipFile(source) as z:
            footprints={Path(n).stem:[json.loads(line) for line in z.read(n).decode('utf-8-sig').splitlines() if line.strip()]
                        for n in z.namelist() if n.startswith('FOOTPRINT/') and n.endswith('.efoo')}
        audit=plan_holes(source_records(source,pcb_id),footprints,read(output/'project.kicad_pcb'),drills)
        audit['manufacturing']=manufacturing
        audit['mask_evidence']=verify_source_masks(manufacturing,audit['actions'])
        files=prepare_library_changes(output,audit['actions'])
    except (ValueError,KeyError,OSError,ModuleNotFoundError) as exc:
        audit['diagnostics'].append({'reason':str(exc)})
        audit['status']='skipped';save(output/'source-hole-audit.json',audit)
        return {'status':'skipped','report':'source-hole-audit.json'}
    result=transactional_stage(output,'npth-fill-repair',audit['actions'],apply_holes,
        lambda label:run_drc(executable,output,label),
        added_objects=[a['pad_uuid'] for a in audit['actions']],
        removed_graphics=[a['graphic_uuid'] for a in audit['actions']],file_changes=files)
    audit['status']=result['status'];save(output/'source-hole-audit.json',audit)
    capture(output,'npth-fill-repair-complete')
    return {'status':result['status'],'action_count':len(audit['actions']),'report':'source-hole-audit.json'}
