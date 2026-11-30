"""Fixed V2 FILL geometry from verified source paths and native identities.

No regeneration from refilled zones. Native save simplifies short gr_poly arcs,
so use source-derived chords of <=50 nm sagitta plus 1 nm coordinate storage.
This is bounded within the authorized 500 nm deviation, not inferred geometry.
This adapter
accepts one simple outer contour; holes, islands and unknown paths are rejected.
"""
from copy import deepcopy
from hashlib import sha256
import math
from uuid import NAMESPACE_URL,uuid5
from ...kicad.kicad_document import S,nodes,one,value
from .epro_regions import registration
from .epro_outline import at,arc_geometry,covered,validate
from ...native.check_determinism import canonical,key

TOLERANCE_MM=.0005
CHORD_ERROR_MM=.00005
LAYERS={1:'F.Cu',2:'B.Cu',5:'F.Mask',6:'B.Mask'}
NATIVE_ANGLE_BASIS = 'KiCad 10.0.6 ParseContour(aInFill=true): ARC/CARC angle divided by 10'
DEGREE_ANGLE_BASIS = 'V2 PCB FILL: degrees, independently matched to source Gerber regions'

def piece(kind,a,b,angle=0):
    return {'kind':kind,'start':tuple(a),'end':tuple(b),'angle':angle,'width':.001,
            'source_id':'contour','index':0}

def source_pieces(path,shift,*,angle_divisor=10):
    def xy(x,y):return (float(x)*.0254+shift[0],-float(y)*.0254+shift[1])
    if path and path[0]=='R':
        if len(path)!=7 or path[5:]!=[0,0]:raise ValueError('unverified_rectangle_rotation_or_corner')
        _,x,y,w,h,_,_=path
        points=[xy(x,y),xy(x+w,y),xy(x+w,y-h),xy(x,y-h)]
        return [piece('line',a,b) for a,b in zip(points,points[1:]+points[:1])]
    if len(path)<2 or not all(isinstance(x,(int,float)) and not isinstance(x,bool) for x in path[:2]):
        raise ValueError('unsupported_FILL_path')
    start=prev=xy(*path[:2]);i=2;result=[]
    while i<len(path):
        token=path[i]
        if token=='L':i+=1;continue
        if token in ('ARC','CARC'):
            if i+3>=len(path):raise ValueError('truncated_FILL_arc')
            angle=-float(path[i+1])/angle_divisor;end=xy(*path[i+2:i+4]);i+=4
            if not 0<abs(angle)<360 or prev==end:raise ValueError('unsupported_FILL_arc_sweep')
            result.append(piece('arc',prev,end,angle));prev=end
        elif isinstance(token,(int,float)) and not isinstance(token,bool):
            end=xy(*path[i:i+2]);i+=2
            if end!=prev:result.append(piece('line',prev,end))
            prev=end
        else:raise ValueError('unsupported_FILL_path_command:'+str(token))
    if prev!=start:result.append(piece('line',prev,start))
    if not result:raise ValueError('empty_FILL_contour')
    return result

def native_pieces(pts):
    def arc(p):
        a,m,b=[tuple(map(float,one(p,k)[1:3])) for k in ('start','mid','end')]
        # Translate before computing the circumcenter: tiny arcs at large board
        # coordinates otherwise lose precision through cancellation.
        ux,uy=m[0]-a[0],m[1]-a[1];vx,vy=b[0]-a[0],b[1]-a[1]
        d=2*(ux*vy-uy*vx)
        if d==0:raise ValueError('degenerate_native_arc')
        uu=ux*ux+uy*uy;vv=vx*vx+vy*vy
        center=(a[0]+(uu*vy-vv*uy)/d,a[1]+(vv*ux-uu*vx)/d)
        ang=lambda p:math.atan2(p[1]-center[1],p[0]-center[0])
        sweep=(ang(b)-ang(a))%math.tau
        if (ang(m)-ang(a))%math.tau>sweep:sweep-=math.tau
        return piece('arc',a,b,math.degrees(sweep))
    vertices=[]
    for p in pts[1:]:
        if str(p[0])=='xy':vertices.append(piece('point',p[1:3],p[1:3]))
        elif str(p[0])=='arc':vertices.append(arc(p))
        else:raise ValueError('unsupported_native_contour')
    if not vertices:raise ValueError('empty_native_contour')
    result=[]
    for p,q in zip(vertices,vertices[1:]+vertices[:1]):
        if p['kind']=='arc':result.append(p)
        if p['end']!=q['start']:result.append(piece('line',p['end'],q['start']))
    for i,p in enumerate(result):p['index']=i
    return result

def arc_bound(a,b):
    """Bound distance between corresponding arc parameters using derivative error."""
    if math.dist(a['start'],b['end'])<math.dist(a['start'],b['start']):
        b={**b,'start':b['end'],'end':b['start'],'angle':-b['angle']}
    ca,ra,sa,wa=arc_geometry(a);cb,rb,sb,wb=arc_geometry(b)
    phase=(sa-sb+math.pi)%math.tau-math.pi
    derivative=abs(ra*wa-rb*wb)+min(abs(ra*wa),abs(rb*wb))*(abs(phase)+abs(wa-wb))
    def bound(l,r,depth):
        mid=(l+r)/2;estimate=math.dist(at(a,mid),at(b,mid))+derivative*(r-l)/2
        if estimate<=TOLERANCE_MM:return estimate
        if depth==16:return estimate
        return max(bound(l,mid,depth+1),bound(mid,r,depth+1))
    return bound(0,1,0)

def boundary_proof(source,target):
    bounds=[]
    for left,right in ((source,target),(target,source)):
        for p in left:
            if p['kind']=='line':
                if not covered(p,right):raise ValueError('FILL_boundary_exceeds_500nm')
                bounds.append(TOLERANCE_MM);continue
            candidates=[q for q in right if q['kind']=='arc' and min(
                max(math.dist(p['start'],q['start']),math.dist(p['end'],q['end'])),
                max(math.dist(p['start'],q['end']),math.dist(p['end'],q['start'])))<=TOLERANCE_MM]
            if len(candidates)!=1:raise ValueError('source_arc_identity_not_unique_within_500nm')
            bound=arc_bound(p,candidates[0])
            if bound>TOLERANCE_MM:raise ValueError('FILL_arc_boundary_exceeds_500nm:'+str(bound))
            bounds.append(bound)
    return {'bidirectional_containment':True,'maximum_certified_mm':max(bounds,default=0),
            'method':'line capsule / paired arc derivative bound; no coordinate alteration',
            'arc_angle_basis':'KiCad 10.0.6 ParseContour(aInFill=true): ARC/CARC angle divided by 10'}

def linear_contour(source, *, angle_basis=NATIVE_ANGLE_BASIS):
    points=[];largest=0
    for p in source:
        count=1
        if p['kind']=='arc':
            _,r,_,sweep=arc_geometry(p)
            step=2*math.acos(max(-1,min(1,1-CHORD_ERROR_MM/r)))
            count=max(1,math.ceil(abs(sweep)/step))
            largest=max(largest,r*(1-math.cos(abs(sweep)/count/2)))
        points.extend(tuple(round(v,6) for v in at(p,i/count)) for i in range(count))
    # Exact integer collinearity only; no simplification tolerance.
    pts=canonical_polygon(points)
    return [S('pts'),*[[S('xy'),*p] for p in pts]],{'bidirectional_containment':True,
        'maximum_certified_mm':largest+math.sqrt(2)*.0000005,
        'max_chord_sagitta_mm':largest,'coordinate_rounding_bound_mm':math.sqrt(2)*.0000005,
        'method':'analytic circular chord sagitta + nearest 1nm coordinate bound',
        'arc_angle_basis':angle_basis}

def canonical_polygon(points):
    pts=[]
    for p in points:
        q=tuple(round(float(v)*1000000) for v in p)
        if not pts or q!=pts[-1]:pts.append(q)
    if pts and pts[-1]==pts[0]:pts.pop()
    changed=True
    while changed and len(pts)>3:
        changed=False;keep=[]
        for i,p in enumerate(pts):
            a=pts[i-1];b=pts[(i+1)%len(pts)]
            cross=(p[0]-a[0])*(b[1]-p[1])-(p[1]-a[1])*(b[0]-p[0])
            forward=(p[0]-a[0])*(b[0]-p[0])+(p[1]-a[1])*(b[1]-p[1])
            if cross==0 and forward>=0:changed=True
            else:keep.append(p)
        pts=keep
    if len(pts)<3:raise ValueError('degenerate_fixed_FILL_polygon')
    # Normalize cyclic start and direction; retain every noncollinear vertex.
    variants=[]
    for seq in (pts,list(reversed(pts))):
        i=min(range(len(seq)),key=seq.__getitem__);variants.append(seq[i:]+seq[:i])
    return [tuple(v/1000000 for v in p) for p in min(variants)]

def verify_fixed_graphics(board,actions):
    graphics={str(value(g,'uuid')):g for g in nodes(board,'gr_poly')}
    for a in actions:
        g=graphics.get(a['graphic_uuid']);expected=a['graphic']
        if g is None or value(g,'layer')!=a['layer'] or str(value(g,'net'))!=a['net']:return False
        if str(value(g,'fill')) not in ('yes','solid') or value(one(g,'stroke') or [],'width')!=0:return False
        pts=one(g,'pts')
        if not pts or any(str(p[0])!='xy' for p in pts[1:]):return False
        if canonical_polygon([p[1:] for p in pts[1:]])!=canonical_polygon([p[1:] for p in one(expected,'pts')[1:]]):return False
    return True

def plan_fills(rows,native,board,identities):
    report={'status':'success','actions':[],'diagnostics':[],'source_semantics':'SOURCE_SEMANTICS_VERIFIED',
            'cross_project_verified':False,'policy':'single simple source contour; source ARC/10; <=50 nm chord sagitta + 1 nm coordinate storage; exact save/reopen vertex verification'}
    shift=registration(rows,board);native_zones=nodes(native,'zone')
    associations=identities.get('zone_associations',{}).get('matched',[])
    for r in rows:
        if r[0]!='FILL':continue
        evidence={'source_id':r[1],'source_record':r}
        try:
            if len(r)!=9 or r[2]!=0 or r[6]!=0 or r[8]!=0 or r[4] not in LAYERS:raise ValueError('unsupported_FILL_flags_or_layer')
            layer=LAYERS[r[4]]
            if (layer.endswith('.Cu') and not r[3]) or (layer.endswith('.Mask') and r[3]):raise ValueError('unverified_FILL_net_layer_combination')
            paths=r[7] if isinstance(r[7][0],list) else [r[7]]
            if len(paths)!=1:raise ValueError('multiple_contours_holes_or_islands_require_lossless_split')
            matched=[m for m in associations if m['source_kind']=='FILL' and m['source_id']==r[1]]
            objs=[o for o in identities.get('objects',[]) if o.get('source_identity')=='FILL:'+r[1]]
            if len(matched)!=1 or len(objs)!=1:raise ValueError('source_FILL_identity_not_unique')
            old=native_zones[matched[0]['target_index']];uid=objs[0]['uuid']
            if sha256(key(canonical(old)).encode()).hexdigest()!=matched[0]['target_fingerprint']:
                raise ValueError('native_identity_evidence_changed')
            current=[z for z in nodes(board,'zone') if str(value(z,'uuid'))==uid]
            if len(current)!=1:raise ValueError('target_FILL_identity_not_unique')
            z=current[0]
            if any(str(value(o,'net'))!=r[3] or value(o,'layer')!=layer for o in (old,z)):raise ValueError('source_FILL_net_or_layer_mismatch')
            if nodes(old,'polygon')!=nodes(z,'polygon'):raise ValueError('native_FILL_bounding_outline_changed')
            contours=nodes(old,'filled_polygon')
            if len(contours)!=1:raise ValueError('cached_holes_or_islands_require_lossless_split')
            source=source_pieces(paths[0],shift)
            for i,p in enumerate(source):p.update(source_id=r[1],index=i)
            source_closed,source_crossings=validate(source)
            if not source_closed or source_crossings:raise ValueError('non_simple_source_FILL_requires_lossless_split')
            pts,proof=linear_contour(source)
            target=native_pieces(pts)
            closed,crossings=validate(target)
            if not closed or crossings:raise ValueError('non_simple_native_FILL_contour:'+str(crossings[:1]))
            gid=str(uuid5(NAMESPACE_URL,'epro-fixed-fill:'+uid))
            graphic=[S('gr_poly'),deepcopy(pts),[S('stroke'),[S('width'),0],[S('type'),S('default')]],
                     [S('fill'),S('yes')],[S('layer'),layer],[S('uuid'),gid]]
            if layer.endswith('.Cu'):graphic.append([S('net'),r[3]])
            report['actions'].append({**evidence,'zone_uuid':uid,'graphic_uuid':gid,'graphic':graphic,
                'before_outline':deepcopy(nodes(z,'polygon')),'net':r[3],'layer':layer,'boundary_proof':proof})
        except (ValueError,TypeError,KeyError,IndexError) as exc:
            report['diagnostics'].append({**evidence,'reason':str(exc)});report['status']='blocked'
    if report['status']=='blocked':report['actions']=[]
    return report

def apply_fills(board,actions):
    work=[]
    for a in actions:
        hits=[z for z in nodes(board,'zone') if str(value(z,'uuid'))==a['zone_uuid']]
        if len(hits)!=1 or nodes(hits[0],'polygon')!=a['before_outline'] or str(value(hits[0],'net'))!=a['net'] or value(hits[0],'layer')!=a['layer']:
            raise ValueError('stale_FILL_replacement')
        work.append((hits[0],a['graphic']))
    for z,g in work:board.remove(z);board.append(deepcopy(g))


def plan_angle_changes(rows, board, fixed_actions, renames=None):
    """Use proven degree paths on verified board FILL graphics only."""
    def arc_angles(path):
        for index, entry in enumerate(path):
            if isinstance(entry, list):
                yield from arc_angles(entry)
            elif entry in ('ARC', 'CARC'):
                if index + 1 >= len(path) or type(path[index + 1]) not in (int, float):
                    raise ValueError('invalid_FILL_angle')
                yield path[index + 1]

    report = {'status': 'no_change', 'actions': [], 'diagnostics': [],
              'source_semantics': 'SOURCE_SEMANTICS_VERIFIED',
              'cross_project_verified': False, 'angle_basis': DEGREE_ANGLE_BASIS}
    curved = []
    try:
        for row in rows:
            if not row or row[0] != 'FILL':
                continue
            angles = list(arc_angles(row[7]))
            if not angles:
                continue
            if any(not math.isfinite(angle) for angle in angles):
                raise ValueError('invalid_FILL_angle')
            if any(abs(angle) > 360 for angle in angles):
                report['diagnostics'].append({'source_id': row[1], 'angles': angles,
                                              'reason': 'possible_decidegree_encoding'})
            curved.append((row, angles))
        if report['diagnostics'] or not curved:
            return report

        shift = registration(rows, board)
        renames = renames or {}
        graphics = nodes(board, 'gr_poly')
        for row, angles in curved:
            matches = [a for a in fixed_actions if a['source_record'] == row]
            if len(matches) != 1:
                raise ValueError('accepted_fixed_FILL_not_unique')
            fixed = matches[0]
            matched_graphics = [g for g in graphics if str(value(g, 'uuid')) == fixed['graphic_uuid']]
            expected = {**fixed, 'net': renames.get(fixed['net'], fixed['net'])}
            if len(matched_graphics) != 1 or not verify_fixed_graphics(board, [expected]):
                raise ValueError('accepted_fixed_FILL_geometry_changed')
            original = matched_graphics[0]
            paths = row[7] if isinstance(row[7][0], list) else [row[7]]
            if len(paths) != 1:
                raise ValueError('multiple_contours_holes_or_islands_require_lossless_split')
            pieces = source_pieces(paths[0], shift, angle_divisor=1)
            closed, crossings = validate(pieces)
            if not closed or crossings:
                raise ValueError('non_simple_degree_FILL_requires_lossless_split')
            points, proof = linear_contour(pieces, angle_basis=DEGREE_ANGLE_BASIS)
            closed, crossings = validate(native_pieces(points))
            if not closed or crossings:
                raise ValueError('non_simple_linearized_degree_FILL')
            updated = deepcopy(original)
            updated[updated.index(one(updated, 'pts'))] = points
            report['actions'].append({**expected, 'graphic': updated, 'before_graphic': deepcopy(original),
                                      'boundary_proof': proof, 'arc_count': len(angles),
                                      'source_paths':paths, 'registration_mm':shift})
    except (ValueError, TypeError, KeyError, IndexError) as exc:
        report.update(status='blocked', actions=[])
        report['diagnostics'].append({'source_id': row[1], 'reason': str(exc)})
        return report

    report['status'] = 'success'
    return report


def apply_angle_changes(board, actions):
    replacements = []
    for action in actions:
        hits = [g for g in nodes(board, 'gr_poly') if str(value(g, 'uuid')) == action['graphic_uuid']]
        if len(hits) != 1 or hits[0] != action['before_graphic']:
            raise ValueError('stale_fixed_FILL_angle_replacement')
        replacements.append((board.index(hits[0]), deepcopy(action['graphic'])))
    for index, graphic in replacements:
        board[index] = graphic


def repair_fill_angles(source, pcb_id, output, executable):
    import json
    from .epro_fill_arc_evidence import verified_regions, verify_sliver_source_feature
    from .epro_fill_evidence import classify_fill_findings
    from ...source.epro_net_audit import source_records
    from .epro_repair import graphic_snapshot, run_drc, save, transactional_stage
    from ...kicad.kicad_document import read
    from ...native.check_determinism import capture

    def load(name):
        return json.loads((output/name).read_text(encoding='utf-8'))

    rows = source_records(source, pcb_id)
    fixed = load('source-fill-audit.json')['actions']
    renames = {item['old']: item['new'] for item in load('net-rename-map.json')['entries']} \
        if (output/'net-rename-map.json').is_file() else {}
    plan = plan_angle_changes(rows, read(output/'project.kicad_pcb'), fixed, renames)
    if plan['status']=='success':
        proofs, skipped = verified_regions(source,output,plan['actions'])
        plan['diagnostics'].extend(skipped)
        plan['actions'] = [{**action,'gerber_angle_evidence':proofs[action['graphic_uuid']]}
                           for action in plan['actions'] if action['graphic_uuid'] in proofs]
        if not plan['actions']:
            plan['status']='no_change'
    save(output/'source-fill-angle-plan.json', plan)
    if plan['status'] != 'success':
        return {'status': plan['status'], 'report': 'source-fill-angle-plan.json'}

    actions = plan['actions']
    changed = {a['graphic_uuid'] for a in actions}
    def verify_graphics(expected, actual):
        left, right = graphic_snapshot(expected), graphic_snapshot(actual)
        for uid in changed:
            left.pop(uid, None)
            right.pop(uid, None)
        return left == right and verify_fixed_graphics(actual, actions)

    cells = [cell for matrix in load('drc-conversion-report.json')['matrix_cells'] for cell in matrix['rules']]
    evidence_actions = {a['graphic_uuid']: {**a, 'net': renames.get(a['net'], a['net'])} for a in fixed}
    evidence_actions.update({a['graphic_uuid']: a for a in actions})
    label = 'fill-angle-repair'
    def extra_proof(policy, category, finding):
        if category != 'violations':
            return None
        return verify_sliver_source_feature(finding,actions,output/'project.kicad_pcb',executable,policy)
    result = transactional_stage(
        output, label, actions, apply_angle_changes,
        lambda phase: run_drc(executable, output, phase),
        removed_graphics=changed, added_graphics=changed, verify_graphics=verify_graphics,
        regression=lambda before, after: classify_fill_findings(
            source, rows, output, list(evidence_actions.values()), before, after, cells, executable,
            artifact_stem='fill-angle', additional_proof=extra_proof))
    capture(output, label+'-complete')
    return {'status': result['status'], 'report': label+'-report.json', 'action_count': len(actions)}

def repair_fills(source,pcb_id,output,executable):
    import json
    from ...kicad.kicad_document import read
    from ...source.epro_net_audit import source_records
    from .epro_repair import save,transactional_stage,run_drc,graphic_snapshot
    from ..rules.epro_matrix import source_rule_regression
    from .epro_fill_evidence import classify_fill_findings
    from ...native.check_determinism import capture
    rows=source_records(source,pcb_id)
    identities=json.loads((output/'native-identities-report.json').read_text(encoding='utf8'))
    plan=plan_fills(rows,read(output/'native-identities-before.kicad_pcb'),read(output/'project.kicad_pcb'),identities)
    save(output/'source-fill-audit.json',plan)
    if plan['status']!='success':return {'status':'blocked','report':'source-fill-audit.json'}
    added={a['graphic_uuid'] for a in plan['actions']}
    def graphics(before,after):
        left=graphic_snapshot(before);right=graphic_snapshot(after)
        for uid in added:left.pop(uid,None);right.pop(uid,None)
        return left==right and verify_fixed_graphics(after,plan['actions'])
    mapping=json.loads((output/'drc-conversion-report.json').read_text(encoding='utf8'))
    cells=[c for m in mapping['matrix_cells'] for c in m['rules']]
    result=transactional_stage(output,'fixed-fill-repair',plan['actions'],apply_fills,
        lambda label:run_drc(executable,output,label),removed_objects=[a['zone_uuid'] for a in plan['actions']],
        added_graphics=added,verify_graphics=graphics,
        regression=lambda before,after:classify_fill_findings(source,rows,output,plan['actions'],before,after,cells,executable))
    capture(output,'fixed-fill-repair-complete')
    return {'status':result['status'],'report':'fixed-fill-repair-report.json','action_count':len(plan['actions'])}
