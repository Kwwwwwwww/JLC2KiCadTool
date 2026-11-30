"""Bounded REGION identity and restriction mapping; never changes an outline."""
from collections import Counter
import statistics

from ...kicad.kicad_document import S, nodes, one, prop, value, set_value

BASIS = 'EasyEDA Pro V2.2 pcb.pdf REGION: flag 7 forbids pours only; flags 2/3/5 forbid components/vias/tracks'


def registration(rows, board):
    refs = {r[3]: r[8] for r in rows if r[0]=='ATTR' and len(r)>8 and r[7]=='Designator'}
    counts = Counter(refs.values())
    fps = {prop(fp,'Reference'):fp for fp in nodes(board,'footprint')}
    fp_counts = Counter(prop(fp,'Reference') for fp in nodes(board,'footprint'))
    offsets=[]
    for r in rows:
        if r[0]!='COMPONENT' or r[1] not in refs:
            continue
        ref=refs[r[1]]
        if counts[ref]!=1 or fp_counts[ref]!=1:
            continue
        at=one(fps[ref],'at')
        offsets.append((at[1]-r[4]*.0254,at[2]+r[5]*.0254))
    if len(offsets)<3:
        raise ValueError('requires_three_unique_component_anchors')
    shift=[round(statistics.median(o[i] for o in offsets)/10)*10 for i in (0,1)]
    if any(max(abs(o[i]-shift[i]) for i in (0,1))>.000251 for o in offsets):
        raise ValueError('inconsistent_native_board_translation')
    return shift


def endpoints(path):
    """Accept only documented line/arc endpoints or unrotated sharp rectangles."""
    if path and path[0]=='R':
        if len(path)!=7 or path[5:]!=[0,0]:
            raise ValueError('unsupported_rectangle_variant')
        _,x,y,w,h,_,_=path
        return [(x,y),(x+w,y),(x+w,y-h),(x,y-h)]
    result=[];i=0
    while i<len(path):
        if path[i]=='L':
            i+=1
        elif path[i]=='ARC':
            if i+3>=len(path) or not isinstance(path[i+1],(int,float)):
                raise ValueError('invalid_arc')
            i+=2
        if i+1>=len(path) or not all(isinstance(v,(int,float)) for v in path[i:i+2]):
            raise ValueError('unsupported_path')
        result.append((path[i],path[i+1]));i+=2
    if len(set(result))<3:
        raise ValueError('insufficient_distinct_endpoints')
    return result


def plan_regions(rows, board):
    audit=[];actions=[]
    try:
        shift=registration(rows,board)
    except ValueError as exc:
        return {'actions':[], 'records':[{'status':'skipped','reason':str(exc)}]}
    zones=[z for z in nodes(board,'zone') if one(z,'keepout')]
    for row in rows:
        if row[0]!='REGION':
            continue
        record={'source_id':row[1], 'source_value':row, 'basis':BASIS,'status':'skipped'}
        try:
            if len(row)!=8 or row[3] not in (1,2) or row[5]!=[7] or len(row[6])!=1:
                raise ValueError('only_single_contour_copper_layer_pour_only_region_verified')
            pts=[(x*.0254+shift[0],-y*.0254+shift[1]) for x,y in endpoints(row[6][0])]
            layer={1:'F.Cu',2:'B.Cu'}[row[3]]
            hits=[]
            for z in zones:
                if value(z,'layer')!=layer or len(nodes(z,'polygon'))!=1:
                    continue
                polygon=one(one(z,'polygon'),'pts')
                target=[p[1:3] for p in nodes(polygon,'xy')]
                for arc in nodes(polygon,'arc'):
                    target.extend(one(arc,k)[1:3] for k in ('start','end') if one(arc,k))
                if all(any(max(abs(p[i]-q[i]) for i in (0,1))<=.001 for q in target) for p in pts):
                    hits.append(z)
            if len(hits)!=1:
                raise ValueError('region_identity_not_unique')
            z=hits[0];record['zone_uuid']=str(value(z,'uuid'))
            desired={'tracks':'allowed','vias':'allowed','pads':'allowed','copperpour':'not_allowed','footprints':'allowed'}
            old={str(c[0]):str(c[1]) for c in one(z,'keepout')[1:]}
            record.update(status='verified', target_before=old, target_setting=desired)
            if old!=desired:
                actions.append(record)
        except (ValueError,IndexError,TypeError) as exc:
            record['reason']=str(exc)
        audit.append(record)
    used=Counter(a['zone_uuid'] for a in actions)
    for a in actions:
        if used[a['zone_uuid']]!=1:
            a.update(status='skipped',reason='multiple_source_regions_match_one_target')
    return {'records':audit,'actions':[a for a in actions if a['status']=='verified']}


def apply_regions(board, actions):
    byid={str(value(z,'uuid')):z for z in nodes(board,'zone')}
    for a in actions:
        z=byid[a['zone_uuid']];keep=one(z,'keepout')
        if {str(c[0]):str(c[1]) for c in keep[1:]}!=a['target_before']:
            raise ValueError('stale_region_plan')
        for name,setting in a['target_setting'].items():
            set_value(keep,name,S(setting))
