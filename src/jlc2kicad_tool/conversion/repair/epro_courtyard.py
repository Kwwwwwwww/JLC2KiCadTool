"""Remove only positively identified native-generated courtyard rectangles.

KiCad 10.0.6 pcb_io_easyedapro_parser.cpp:1035-1050 constructs a front
courtyard from the F.Cu/F.Fab/F.Paste/F.Mask/Edge.Cuts bounding box + .25mm.
LayerToKi maps no source layer to courtyard. Unknown geometry and source
layers explicitly named courtyard are refused, never erased by layer alone.
"""
from collections import defaultdict
from copy import deepcopy
import json
import math
from pathlib import Path
from zipfile import ZipFile
from ...kicad.kicad_document import nodes,one,value,prop,read

LAYERS={'F.Cu','F.Fab','F.Paste','F.Mask','Edge.Cuts'}
TOL=0.000005  # integer-IU bounding boxes + decimal serialization, not geometry tolerance


def _bbox(points,width=0):
    return [min(x for x,y in points)-width/2,min(y for x,y in points)-width/2,
            max(x for x,y in points)+width/2,max(y for x,y in points)+width/2]


def _arc_points(n):
    a=one(n,'start')[1:3];b=one(n,'mid')[1:3];c=one(n,'end')[1:3]
    ax,ay=a;bx,by=b;cx,cy=c
    den=2*(ax*(by-cy)+bx*(cy-ay)+cx*(ay-by))
    if abs(den)<1e-14:raise ValueError('degenerate arc')
    ux=((ax*ax+ay*ay)*(by-cy)+(bx*bx+by*by)*(cy-ay)+(cx*cx+cy*cy)*(ay-by))/den
    uy=((ax*ax+ay*ay)*(cx-bx)+(bx*bx+by*by)*(ax-cx)+(cx*cx+cy*cy)*(bx-ax))/den
    start,mid,end=[math.atan2(y-uy,x-ux) for x,y in (a,b,c)]
    ccw=(mid-start)%math.tau<=(end-start)%math.tau
    r=math.dist(a,(ux,uy));pts=[a,b,c]
    for ang in (0,math.pi/2,math.pi,3*math.pi/2):
        inside=(ang-start)%math.tau<=(end-start)%math.tau if ccw else (start-ang)%math.tau<=(start-end)%math.tau
        if inside:pts.append((ux+r*math.cos(ang),uy+r*math.sin(ang)))
    return pts


def _graphic_box(n):
    kind=str(n[0]);stroke=one(n,'stroke');width=float(value(stroke,'width',0)) if stroke else float(value(n,'width',0))
    if kind.endswith(('_line','_rect')):pts=[one(n,'start')[1:3],one(n,'end')[1:3]]
    elif kind.endswith('_poly'):
        raw=one(n,'pts')[1:]
        pts=[]
        for p in raw:
            if str(p[0])=='xy':pts.append(p[1:3])
            elif str(p[0])=='arc':pts.extend(_arc_points(p))
            else:raise ValueError('unsupported polygon segment')
    elif kind.endswith('_arc'):pts=_arc_points(n)
    elif kind.endswith('_circle'):
        c=one(n,'center')[1:3];r=math.dist(c,one(n,'end')[1:3]);pts=[(c[0]-r,c[1]-r),(c[0]+r,c[1]+r)]
    else:raise ValueError('unsupported bounding geometry '+kind)
    return _bbox(pts,width)


def _pad_box(p,parent_rotation):
    at=one(p,'at');cx,cy=at[1:3];angle=(float(at[3]) if len(at)>3 else 0)-parent_rotation
    size=one(p,'size')[1:3];shape=str(p[3])
    if abs(angle/90-round(angle/90))>1e-7:raise ValueError('nonorthogonal pad bbox not verified')
    if shape not in ('rect','oval','circle','roundrect','custom'):raise ValueError('unsupported pad bbox '+shape)
    sx,sy=size
    if round(angle/90)%2:sx,sy=sy,sx
    result=[cx-sx/2,cy-sy/2,cx+sx/2,cy+sy/2]
    if shape=='custom':
        for primitive in one(p,'primitives')[1:]:
            b=_graphic_box(primitive)
            corners=[(b[0],b[1]),(b[0],b[3]),(b[2],b[1]),(b[2],b[3])]
            a=math.radians(-angle);pts=[(cx+x*math.cos(a)-y*math.sin(a),cy+x*math.sin(a)+y*math.cos(a)) for x,y in corners]
            q=_bbox(pts);result=[min(result[0],q[0]),min(result[1],q[1]),max(result[2],q[2]),max(result[3],q[3])]
    return result


def synthesized_rectangle(fp,source_rows):
    if not source_rows:raise ValueError('missing source footprint')
    if any(r[0]=='LAYER' and any('courtyard' in str(v).lower() or 'crtyd' in str(v).lower() for v in r[2:4]) for r in source_rows):
        raise ValueError('source courtyard layer exists; preserve')
    known={'DOCTYPE','HEAD','CANVAS','LAYER','LAYER_PHYS','ACTIVE_LAYER','PREFERENCE','ATTR','FILL','POLY','PAD'}
    if any(r[0] not in known for r in source_rows):raise ValueError('unverified source footprint record')
    candidates=[n for n in fp if isinstance(n,list) and str(n[0]).startswith('fp_') and value(n,'layer') in ('F.CrtYd','B.CrtYd')]
    if len(candidates)!=1 or str(candidates[0][0])!='fp_rect' or value(candidates[0],'layer')!='F.CrtYd':
        raise ValueError('not exactly one native front rectangle')
    rect=candidates[0]
    if str(value(rect,'fill')) not in ('none','no') or abs(float(value(one(rect,'stroke'),'width',0))-.05)>1e-9:
        raise ValueError('courtyard style differs from native default')
    boxes=[];at=one(fp,'at');rot=float(at[3]) if at and len(at)>3 else 0
    for n in fp:
        if not isinstance(n,list):continue
        k=str(n[0])
        if k=='pad':
            ls=one(n,'layers') or []
            if any(str(x) in LAYERS or str(x) in ('*.Cu','*.Mask','*.Paste') for x in ls[1:]):boxes.append(_pad_box(n,rot))
        elif k.startswith('fp_') and value(n,'layer') in LAYERS:
            # This exact Fab reference is added AFTER native courtyard construction.
            if k=='fp_text' and str(n[1])=='user' and n[2]=='${REFERENCE}':continue
            boxes.append(_graphic_box(n))
        elif k=='zone' and value(n,'layer') in LAYERS:raise ValueError('footprint-zone bounding semantics unverified')
    if not boxes:raise ValueError('empty source-layer bounding box')
    bounds=[min(b[0] for b in boxes),min(b[1] for b in boxes),max(b[2] for b in boxes),max(b[3] for b in boxes)]
    expected=[bounds[0]-.25,bounds[1]-.25,bounds[2]+.25,bounds[3]+.25]
    actual=_bbox([one(rect,'start')[1:3],one(rect,'end')[1:3]])
    error=max(abs(a-b) for a,b in zip(actual,expected))
    if error>TOL:raise ValueError('bbox+.25 mismatch: '+str({'actual':actual,'expected':expected,'max_error_mm':error}))
    return rect,{'body_bbox_mm':bounds,'courtyard_bbox_mm':actual,'expected_mm':expected,'max_error_mm':error,
                 'source_layer_evidence':'10.0.6 LayerToKi has no courtyard mapping; no explicit source courtyard layer',
                 'basis':'pcb_io_easyedapro_parser.cpp:1035-1050; footprint.cpp:GetLayerBoundingBox'}


def plan_courtyards(source,pcb_id,output):
    from ...source.epro_net_audit import source_records
    rows=source_records(source,pcb_id);attrs=defaultdict(dict)
    for r in rows:
        if r[0]=='ATTR':attrs[r[3]][r[7]]=r[8]
    byref=defaultdict(list)
    for cid,a in attrs.items():
        if a.get('Footprint') and a.get('Designator'):byref[a['Designator']].append((cid,a['Footprint']))
    with ZipFile(source) as z:
        footprints={Path(n).stem:[json.loads(s) for s in z.read(n).decode('utf8').splitlines() if s.strip()]
                    for n in z.namelist() if n.startswith('FOOTPRINT/') and n.endswith('.efoo')}
    report={'status':'success','actions':[],'diagnostics':[],'footprints':[]};changes={}
    identity_file=output/'native-identities-report.json'
    identities=defaultdict(list)
    if identity_file.is_file():
        for i in json.loads(identity_file.read_text(encoding='utf8')).get('objects',[]):
            if i.get('kind')=='footprint' and str(i.get('source_identity')).startswith('COMPONENT:'):
                identities[i['uuid']].append(i['source_identity'].split(':',1)[1])
    board_fps=nodes(read(output/'project.kicad_pcb'),'footprint');library_sources=defaultdict(set)
    for fp in board_fps:
        matches=byref[prop(fp,'Reference')]
        for cid,fid in matches:library_sources[str(fp[1])].add(fid)
    for fp in board_fps:
        ref=prop(fp,'Reference');entry={'reference':ref,'footprint_uuid':str(value(fp,'uuid')),'library':str(fp[1])}
        try:
            ids=identities[entry['footprint_uuid']]
            if len(ids)==1 and attrs[ids[0]].get('Footprint'):cid,fid=ids[0],attrs[ids[0]]['Footprint']
            elif len(byref[ref])==1:cid,fid=byref[ref][0]
            elif len(library_sources[str(fp[1])])==1:
                cid=None;fid=next(iter(library_sources[str(fp[1])]))
                entry['association']='shared local library with a unique source footprint; no invented source component'
            else:raise ValueError('source component not unique')
            entry.update(source_component_id=cid,source_footprint_id=fid)
            rect,proof=synthesized_rectangle(fp,footprints[fid]);entry['proof']=proof
            lib,name=str(fp[1]).split(':',1);path=(output/(lib+'.pretty')/(name+'.kicad_mod')).resolve()
            if not path.is_relative_to(output.resolve()):raise ValueError('library outside output')
            if path not in changes:
                before=path.read_bytes();library=read(path);lr,lp=synthesized_rectangle(library,footprints[fid]);library.remove(lr)
                changes[path]={'path':path,'before':before,'after':library,'proof':lp}
            report['actions'].append({**entry,'graphic_uuid':str(value(rect,'uuid')),'before':deepcopy(rect)})
            entry['status']='verified_synthetic'
        except (ValueError,KeyError,IndexError,TypeError,OSError) as exc:
            entry.update(status='preserved',reason=str(exc));report['diagnostics'].append(entry.copy())
        report['footprints'].append(entry)
    # A library is shared: preserve it if any instance of that library is unproved.
    badlibs={e['library'] for e in report['diagnostics']}
    report['actions']=[a for a in report['actions'] if a['library'] not in badlibs]
    files=[c for p,c in changes.items() if p.parent.stem+':'+p.stem not in badlibs]
    return report,files


def apply_courtyards(board,actions):
    fps={str(value(f,'uuid')):f for f in nodes(board,'footprint')}
    for a in actions:
        fp=fps[a['footprint_uuid']];hits=[n for n in fp if isinstance(n,list) and str(value(n,'uuid'))==a['graphic_uuid']]
        if len(hits)!=1 or hits[0]!=a['before']:raise ValueError('stale courtyard')
        fp.remove(hits[0])


def repair_courtyards(source,pcb_id,output,executable):
    from .epro_repair import save,transactional_stage,run_drc
    plan,files=plan_courtyards(source,pcb_id,output);save(output/'source-courtyard-audit.json',plan)
    result=transactional_stage(output,'courtyard-repair',plan['actions'],apply_courtyards,
        lambda label:run_drc(executable,output,label),removed_graphics=[a['graphic_uuid'] for a in plan['actions']],file_changes=files)
    return {'status':result['status'],'action_count':len(plan['actions']),'preserved_count':len(plan['diagnostics']),'report':'courtyard-repair-report.json'}
