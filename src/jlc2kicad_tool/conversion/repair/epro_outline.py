"""Bounded, deterministic V2 POLY outline planning in source mil coordinates.

Policy is the user's width-envelope A1 rule, not a claim about every factory's
routing interpretation. Only degree-one endpoints can be joined, except the
explicitly authorized removal of a wholly covered dangling arc at a trimmed
line endpoint, subject to the final whole-board gate. Exact source ID/index order
breaks ties, never heap address or project/reference/name-specific constants.
The result is atomic: any open, branching, crossing, unknown or uncertified
geometry preserves all original records and reports the attempted operations.
"""
from collections import defaultdict
from copy import deepcopy
from decimal import Decimal
import math
from uuid import NAMESPACE_URL, uuid5

MM_PER_MIL = .0254
ROUNDING_EPS = 1e-8  # numerical intersection classification, not a joining tolerance
PARALLEL_ANGLE_DEG = .1
COLLINEAR_OFFSET_MM = 1e-6


def number(x):
    if isinstance(x, bool) or not isinstance(x, (int, float, Decimal)):
        raise ValueError('unsupported nonnumeric outline field')
    d = Decimal(str(x))
    if not d.is_finite():
        raise ValueError('unsupported nonfinite outline field')
    return d


def point(path, i):
    return number(path[i]), number(path[i+1])


def identity(p):
    return p['source_id'], p['index']


def rectangle_pieces(path, source_id, width):
    """Expand the documented R contour for validation without rewriting it."""
    if len(path) not in (6,7):
        raise ValueError('unsupported_rectangle_outline_arity')
    left,top,w,h,angle=map(number,path[1:6])
    radius=number(path[6]) if len(path)==7 else Decimal(0)
    if angle or min(w,h)<=0 or radius<0 or 2*radius>=min(w,h):
        raise ValueError('unsupported_rectangle_outline_rotation_or_radius')
    right,bottom=left+w,top-h
    if radius:
        points=[(left+radius,top),(right-radius,top),(right,top-radius),(right,bottom+radius),
                (right-radius,bottom),(left+radius,bottom),(left,bottom+radius),(left,top-radius)]
    else:
        points=[(left,top),(right,top),(right,bottom),(left,bottom)]
    result=[]
    for index,(start,end) in enumerate(zip(points,points[1:]+points[:1])):
        arc=bool(radius and index%2)
        result.append(dict(source_id=source_id,index=index,kind='arc' if arc else 'line',
                           start=start,end=end,width=width,angle=Decimal(-90) if arc else None))
    return result


def parse_outline(rows):
    pieces = []; used = set()
    for row in rows:
        if not row or row[0] != 'POLY' or len(row) <= 4 or row[4] != 11:
            continue
        if len(row) != 8 or row[3] or not isinstance(row[1], str) or row[1] in used:
            raise ValueError('unsupported/conflicting layer 11 POLY record')
        used.add(row[1]); width = number(row[5]); path = row[6]
        if width <= 0 or not isinstance(path, list) or len(path) < 5:
            raise ValueError('unsupported outline width/path')
        if path[0]=='R':
            pieces.extend(rectangle_pieces(path,row[1],width))
            continue
        start = point(path, 0); i = 2; index = 0
        while i < len(path):
            token = path[i]; i += 1
            if token not in ('L', 'ARC'):
                raise ValueError('unsupported outline path '+str(token))
            angle = number(path[i]) if token == 'ARC' else None
            if token == 'ARC':
                i += 1
                if not angle or abs(angle) >= 360:
                    raise ValueError('unsupported degenerate/full-circle arc')
            before_index = index
            while i < len(path) and not isinstance(path[i], str):
                end = point(path, i); i += 2
                if start == end:
                    raise ValueError('unsupported zero-length outline primitive')
                pieces.append(dict(source_id=row[1], index=index, kind='arc' if angle else 'line',
                                   start=start, end=end, width=width, angle=angle))
                index += 1; start = end
                if token == 'ARC':
                    break
            if index == before_index:
                raise ValueError('unsupported path command without endpoint')
    return pieces


def graph(pieces):
    result = defaultdict(list)
    for p in pieces:
        for end in ('start', 'end'):
            result[p[end]].append((p, end))
    return result


def arc_geometry(p):
    a, b = p['start'], p['end']; angle = math.radians(float(p['angle']))
    dx, dy = float(b[0]-a[0]), float(b[1]-a[1])
    factor = 1/(2*math.tan(angle/2))
    c = (float(a[0]+b[0])/2-dy*factor, float(a[1]+b[1])/2+dx*factor)
    radius = math.dist(c, a)
    start = math.atan2(float(a[1])-c[1], float(a[0])-c[0])
    return c, radius, start, angle


def on_arc(q, p):
    c, _, start, sweep = arc_geometry(p)
    angle = math.atan2(float(q[1])-c[1], float(q[0])-c[0])
    travel = (angle-start) % (2*math.pi) if sweep > 0 else (start-angle) % (2*math.pi)
    return travel <= abs(sweep)+1e-10 or 2*math.pi-travel <= 1e-10


def at(p, t):
    if t == 0: return tuple(map(float, p['start']))
    if t == 1: return tuple(map(float, p['end']))
    if p['kind'] == 'line':
        return tuple(float(a)+(float(b)-float(a))*t for a,b in zip(p['start'],p['end']))
    c,r,start,sweep = arc_geometry(p)
    return c[0]+r*math.cos(start+sweep*t), c[1]+r*math.sin(start+sweep*t)


def point_distance(q, p):
    if p['kind'] == 'arc':
        c,r,_,_ = arc_geometry(p)
        if on_arc(q,p): return abs(math.dist(q,c)-r)
        return min(math.dist(q,p['start']),math.dist(q,p['end']))
    a,b = p['start'],p['end']
    dx,dy=float(b[0]-a[0]),float(b[1]-a[1])
    t=max(0,min(1,((float(q[0])-float(a[0]))*dx+(float(q[1])-float(a[1]))*dy)/(dx*dx+dy*dy)))
    return math.dist(q,(float(a[0])+dx*t,float(a[1])+dy*t))


def covered(p, owners):
    """Certify the whole curve lies in a union of source stroke envelopes.

    Convex line capsules need just two endpoint tests. For arcs/unions, the
    distance function is 1-Lipschitz; a midpoint plus half the curve length
    certifies an interval. Failure to certify is rejection, never tolerance.
    """
    if p['kind']=='line':
        length=math.dist(p['start'],p['end'])
    else:
        _,r,_,angle=arc_geometry(p); length=r*abs(angle)
    def interval(left,right,depth):
        a,b=at(p,left),at(p,right)
        if p['kind']=='line' and any(o['kind']=='line' and
                max(point_distance(a,o),point_distance(b,o)) <= float(o['width'])/2 for o in owners):
            return True
        mid=(left+right)/2; q=at(p,mid)
        clearance=max(float(o['width'])/2-point_distance(q,o) for o in owners)
        if clearance >= length*(right-left)/2: return True
        if clearance < 0 or depth==20: return False
        return interval(left,mid,depth+1) and interval(mid,right,depth+1)
    return bool(owners) and interval(0,1,0)


def merge_pair(a, ae, b, be):
    if (identity(b),be) < (identity(a),ae): a,ae,b,be=b,be,a,ae
    first,second=a[ae],b[be]; distance=math.dist(first,second)
    if distance <= 0 or distance > float(min(a['width'],b['width'])):
        raise ValueError('endpoints outside permitted nonzero width distance')
    action={'source_a':identity(a),'end_a':ae,'source_b':identity(b),'end_b':be,
            'old_point_mil':second,'new_point_mil':first,'distance_mm':distance*MM_PER_MIL}
    if b['kind']=='arc':
        # Moving a nonzero circular-arc endpoint changes its specified circle;
        # retain the arc exactly and bridge endpoints, including both source IDs.
        name='outline_bridge_'+str(uuid5(NAMESPACE_URL,repr((identity(a),ae,identity(b),be))))
        extra=dict(source_id=name,index=0,kind='line',start=first,end=second,
                   width=min(a['width'],b['width']),angle=None)
        action.update(method='bridge',envelope_verified=True,
                      envelope_basis='endpoint disks overlap because distance <= min(widths)')
        return action,extra
    old=deepcopy(b);b[be]=first
    valid=covered(b,[a,old])
    action.update(method='merge',envelope_verified=valid,
                  envelope_basis='whole moved line certified inside original source stroke union')
    if not valid: b[be]=second
    return action,None


def _line_length_squared(p):
    return sum((b-a)**2 for a,b in zip(p['start'],p['end']))


def _line_angle(a,b):
    u=tuple(y-x for x,y in zip(a['start'],a['end']))
    v=tuple(y-x for x,y in zip(b['start'],b['end']))
    dot=abs(float(sum(x*y for x,y in zip(u,v))))
    return math.degrees(math.acos(min(1,max(0,dot/math.sqrt(float(_line_length_squared(a)*_line_length_squared(b)))))))


def _projection(q,line):
    """Decimal projection preserves an exact shared graph vertex on both lines."""
    v=tuple(b-a for a,b in zip(line['start'],line['end']))
    t=sum((x-a)*d for x,a,d in zip(q,line['start'],v))/_line_length_squared(line)
    projected=tuple(a+t*d for a,d in zip(line['start'],v))
    return t,projected,math.dist(q,projected)


def align_collinear(a,ae,b,be,source):
    """Extend facing open straight-line ends; lower source identity stays fixed.

    The caller checks graph degree=1. Slightly nonparallel lines still must
    satisfy the user's much tighter 1e-6 mm perpendicular-offset bound at both
    candidate endpoints. This never rounds a coordinate to a tolerance grid.
    """
    if a['kind']!='line' or b['kind']!='line':return None
    angle=_line_angle(a,b)
    if angle>PARALLEL_ANGLE_DEG:return None
    offsets=(_projection(a[ae],b)[2],_projection(b[be],a)[2])
    if max(offsets)*MM_PER_MIL>COLLINEAR_OFFSET_MM:return None
    t0,t1=(_projection(b[end],a)[0] for end in ('start','end'))
    low,high=min(t0,t1),max(t0,t1)
    if low>1:
        facing_a='end';facing_b='start' if t0<t1 else 'end';gap=low-1
    elif high<0:
        facing_a='start';facing_b='start' if t0>t1 else 'end';gap=-high
    else:return None  # overlap is handled by the following projection phase
    along_gap=float(gap)*math.sqrt(float(_line_length_squared(a)))
    if ae!=facing_a or be!=facing_b or along_gap>float(min(a['width'],b['width'])):return None
    if (identity(b),be)<(identity(a),ae):a,ae,b,be=b,be,a,ae
    before=b[be];target=a[ae];changed=deepcopy(b);changed[be]=target
    if changed['start']==changed['end']:return None
    verified=covered(changed,source)
    action={'method':'collinear','source_a':identity(a),'end_a':ae,'source_b':identity(b),'end_b':be,
            'old_point_mil':before,'new_point_mil':target,'distance_mm':math.dist(before,target)*MM_PER_MIL,
            'along_gap_mm':along_gap*MM_PER_MIL,'perpendicular_offset_mm':max(offsets)*MM_PER_MIL,
            'angle_deg':angle,'trimmed_length_mm':0,'envelope_verified':verified,
            'envelope_basis':'whole extended line inside unchanged original source stroke union'}
    if verified:b[be]=target
    return action


def _parallel_eligibility(a,ae,b):
    if a['kind']!='line' or b['kind']!='line' or _line_length_squared(a)>=_line_length_squared(b):return None
    angle=_line_angle(a,b)
    if angle>PARALLEL_ANGLE_DEG:return None
    t,projected,offset=_projection(a[ae],b)
    if offset>float(min(a['width'],b['width']))/2:return None
    t0,t1=(_projection(a[end],b)[0] for end in ('start','end'))
    if min(max(t0,t1),Decimal(1))<=max(min(t0,t1),Decimal(0)):return None
    if not 0<=t<=1:return None
    return dict(t=t,projected=projected,offset=offset,angle=angle)


def align_parallel(a,ae,b,be,source):
    """Project short A's open end and trim the explicitly certified end of B.

    The caller proves B is open or attached only to a removable dangling arc.
    A's other endpoint and all retained arcs stay exactly fixed.
    """
    eligible=_parallel_eligibility(a,ae,b)
    if eligible is None:return None
    projected=eligible['projected'];t=eligible['t']
    remaining=(1-t) if be=='start' else t
    if remaining<=0:return None
    trim=math.dist(b[be],projected)
    if trim==0:return None
    old_a,old_b=a[ae],b[be]
    changed_a,changed_b=deepcopy(a),deepcopy(b)
    changed_a[ae]=projected;changed_b[be]=projected
    if changed_a['start']==changed_a['end']:return None
    verified=covered(changed_a,source) and covered(changed_b,source)
    action={'method':'parallel_projection','source_a':identity(a),'end_a':ae,'source_b':identity(b),'end_b':be,
            'old_point_mil':old_a,'new_point_mil':projected,
            'baseline_old_endpoint_mil':old_b,'baseline_new_endpoint_mil':projected,
            'distance_mm':math.dist(old_a,projected)*MM_PER_MIL,
            'perpendicular_offset_mm':eligible['offset']*MM_PER_MIL,'angle_deg':eligible['angle'],
            'trimmed_length_mm':trim*MM_PER_MIL,
            'baseline_remaining_length_mm':float(remaining)*math.sqrt(float(_line_length_squared(b)))*MM_PER_MIL,
            'envelope_verified':verified,
            'envelope_basis':'both changed centerlines certified inside unchanged original source stroke union'}
    if verified:a[ae]=projected;b[be]=projected
    return action


def _open_ends(pieces):
    return sorted((identity(p),end,p) for owners in graph(pieces).values() if len(owners)==1 for p,end in owners)


def _align_lines(pieces,source,report,phase):
    while True:
        ends=_open_ends(pieces);action=None
        if phase=='collinear':
            for i,(_,ae,a) in enumerate(ends):
                for _,be,b in ends[i+1:]:
                    if a is b:continue
                    action=align_collinear(a,ae,b,be,source)
                    if action:break
                if action:break
        else:
            for _,ae,a in ends:
                for b in sorted(pieces,key=identity):
                    if a is b:continue
                    eligible=_parallel_eligibility(a,ae,b)
                    if eligible is None:continue
                    # Trim the side overlapping A, never the other side just
                    # because it has an open end or a lexically earlier name.
                    other='end' if ae=='start' else 'start'
                    other_t=_projection(a[other],b)[0]
                    be='start' if other_t<eligible['t'] else 'end'
                    owners=graph(pieces)[b[be]];remove=None
                    if len(owners)!=1:
                        neighbors=[p for p,end in owners if p is not b]
                        if len(owners)==2 and len(neighbors)==1 and neighbors[0]['kind']=='arc':
                            candidate=neighbors[0]
                            far='end' if candidate['start']==b[be] else 'start'
                            changed_a,changed_b=deepcopy(a),deepcopy(b)
                            changed_a[ae]=eligible['projected'];changed_b[be]=eligible['projected']
                            # Explicit user extension: detach only a whole
                            # dangling arc contained in retained stroke bands.
                            # Global closed/noncrossing validation is atomic
                            # after ALL such deletions, not after each one.
                            bands=[p for p in pieces if p not in (a,b,candidate) and p['kind']=='line']+[changed_a,changed_b]
                            source_bands=sorted((p for p in source if p['kind']=='line'),key=identity)
                            if (len(graph(pieces)[candidate[far]])==1 and covered(candidate,bands)
                                    and covered(candidate,source_bands)):remove=candidate
                        if remove is None:
                            diagnostic={'phase':phase,'source_a':identity(a),'end_a':ae,'source_b':identity(b),'end_b':be,
                                        'reason':'trim_end_not_open_or_certified_redundant_dangling_arc'}
                            if diagnostic not in report['projection_diagnostics']:report['projection_diagnostics'].append(diagnostic)
                            continue
                    action=align_parallel(a,ae,b,be,source)
                    if action and action['envelope_verified'] and remove:
                        pieces.remove(remove)
                        action['deleted_dangling_arc']={'source':identity(remove),'start_mil':remove['start'],'end_mil':remove['end'],
                            'angle_deg':remove['angle'],'envelope_verified':True,
                            'covered_by':[identity(p) for p in bands if covered(remove,[p])],
                            'source_line_envelope_verified':True,
                            'source_covered_by':[identity(p) for p in source_bands if covered(remove,[p])],
                            'basis':'whole arc inside original source line bands and retained line bands; final whole-board gate required'}
                    if action:break
                if action:break
        if action is None:return True
        report['actions'].append(action)
        if not action['envelope_verified']:
            report.update(status='blocked',reason='projected or extended centerline leaves original source envelope')
            return False


def intersections(a,b):
    """Analytic primitive intersections; coincident arcs are refused conservatively."""
    def cross(u,v):return u[0]*v[1]-u[1]*v[0]
    if a['kind']=='line' and b['kind']=='line':
        p=at(a,0);q=at(b,0);u=tuple(y-x for x,y in zip(p,at(a,1)));v=tuple(y-x for x,y in zip(q,at(b,1)))
        w=tuple(y-x for x,y in zip(p,q));den=cross(u,v)
        if abs(den)<=1e-12:
            if abs(cross(w,u))>1e-9:return []
            hits=[pt for pt in (p,at(a,1),q,at(b,1)) if point_distance(pt,a)<ROUNDING_EPS and point_distance(pt,b)<ROUNDING_EPS]
            return list(dict.fromkeys(hits))
        t,s=cross(w,v)/den,cross(w,u)/den
        return [(p[0]+u[0]*t,p[1]+u[1]*t)] if 0<=t<=1 and 0<=s<=1 else []
    if a['kind']=='arc' and b['kind']=='line':a,b=b,a
    if a['kind']=='line':
        c,r,_,_=arc_geometry(b);p=at(a,0);end=at(a,1);u=(end[0]-p[0],end[1]-p[1]);v=(p[0]-c[0],p[1]-c[1])
        aa=sum(x*x for x in u);bb=2*sum(x*y for x,y in zip(u,v));cc=sum(x*x for x in v)-r*r
        disc=bb*bb-4*aa*cc
        if disc<0:return []
        ts={(-bb+sign*math.sqrt(disc))/(2*aa) for sign in (-1,1)}
        return [q for t in ts if 0<=t<=1 for q in [(p[0]+u[0]*t,p[1]+u[1]*t)] if on_arc(q,b)]
    c,r,_,_=arc_geometry(a);d,s,_,_=arc_geometry(b);distance=math.dist(c,d)
    if distance<ROUNDING_EPS:
        if abs(r-s)>ROUNDING_EPS:return []
        # Detect shared endpoints and any interior overlap, not arbitrary merging.
        return [q for q in [at(a,0),at(a,.5),at(a,1),at(b,0),at(b,.5),at(b,1)] if on_arc(q,a) and on_arc(q,b)]
    if distance>r+s or distance<abs(r-s):return []
    x=(r*r-s*s+distance*distance)/(2*distance);h=math.sqrt(max(0,r*r-x*x))
    ux,uy=(d[0]-c[0])/distance,(d[1]-c[1])/distance
    return [q for sign in (-1,1) for q in [(c[0]+ux*x-sign*uy*h,c[1]+uy*x+sign*ux*h)] if on_arc(q,a) and on_arc(q,b)]


def validate(pieces):
    g=graph(pieces);bad=[]
    for i,a in enumerate(pieces):
        for b in pieces[i+1:]:
            common=set((a['start'],a['end'])) & set((b['start'],b['end']))
            hits=[]
            for q in intersections(a,b):
                # Tangent quadratic/circle solutions can differ by floating
                # roundoff. Cluster only intersection calculations, never
                # source endpoints or joining distances.
                if not any(math.dist(q,p)<ROUNDING_EPS for p in hits):hits.append(q)
            line_overlap=a['kind']==b['kind']=='line' and len(hits)>1
            if line_overlap or any(not any(math.dist(q,p)<ROUNDING_EPS for p in common) for q in hits):
                bad.append({'a':identity(a),'b':identity(b),'points_mil':hits})
    return bool(g) and all(len(v)==2 for v in g.values()),bad


def plan_outline(rows):
    report={'policy':'direction-preserving-outline-v3','status':'no_change','actions':[],
            'diagnostics':[],'true_openings':[],'all_degrees_two':False,'self_intersections':[],
            'phase_order':['corner_extension','parallel','bridge'],'projection_diagnostics':[],
            'production_scope':'layer11 unnetted L/ARC POLY repair; unrotated R contours validated without modification',
            'basis':'User A1 width-envelope policy; V2 POLY L/ARC/R semantics from KiCad 10.0.6 ParsePoly',
            'gko_cross_check':'Not performed by the source-only planner; required for manufacturing acceptance'}
    try:pieces=parse_outline(rows)
    except (ValueError,IndexError,TypeError) as exc:
        report.update(status='blocked',reason=str(exc));return deepcopy(rows),report
    if not pieces:return deepcopy(rows),report
    source=deepcopy(pieces);pieces.sort(key=identity)
    from .epro_outline_motion import apply_direction_preserving, direction_checks, modification_inventory
    # Legacy unconstrained endpoint merging is no longer on the production path.
    pieces=apply_direction_preserving(pieces,source,report)
    # A redundant whole primitive may be deleted only if that single deletion
    # already leaves closed nonintersecting loops; trimming/splitting interiors
    # is deliberately not inferred from overlapping stroke bands.
    redundant=[]
    for p in sorted(pieces,key=identity,reverse=True):
        owners=[q for q in pieces if q is not p and covered(p,[q])]
        if not owners:continue
        remaining=[q for q in pieces if q is not p]
        closed,crossings=validate(remaining)
        candidate={'source':identity(p),'covered_by':[identity(q) for q in owners],
                   'closed_after_deletion':closed,'crossings_after_deletion':len(crossings)}
        redundant.append(candidate)
        if closed and not crossings:
            report['actions'].append(dict(candidate,method='delete',envelope_verified=True))
            pieces=remaining
    report['redundancy_candidates']=redundant
    report['direction_checks']=direction_checks(source,pieces)
    report['geometry_modifications']=modification_inventory(source,pieces)
    report['xor_increment_budget_mm2']=1.5*sum(x['theoretical_xor_increment_mm2'] for x in report['geometry_modifications'])
    if any(not x['verified'] for x in report['direction_checks']):
        report.update(status='blocked',reason='original line direction or retained arc geometry changed')
        return deepcopy(rows),report
    original_by_id={identity(p):p for p in source}
    envelope=[]
    for p in pieces:
        old=original_by_id.get(identity(p))
        if old==p:continue
        verified=covered(p,source)
        envelope.append({'source':identity(p),'verified':verified,
                         'basis':'whole centerline inside unchanged original source stroke union'})
    report['original_envelope_checks']=envelope
    if any(not item['verified'] for item in envelope):
        report.update(status='blocked',reason='changed centerline outside original source envelope')
        return deepcopy(rows),report
    closed,crossings=validate(pieces)
    report.update(all_degrees_two=closed,self_intersections=crossings)
    # Recheck each deferred arc deletion against FINAL retained bands: later
    # endpoint merges may have moved a band that certified the initial trim.
    kept_lines=[p for p in pieces if p['kind']=='line']
    for action in report['actions']:
        deleted=action.get('deleted_dangling_arc')
        if not deleted:continue
        old=original_by_id[tuple(deleted['source'])]
        verified=covered(old,kept_lines)
        deleted.update(final_retained_envelope_verified=verified,
                       final_all_degrees_two=closed,final_self_intersections=len(crossings),
                       final_covered_by=[identity(p) for p in kept_lines if covered(old,[p])])
        if not verified:
            report.update(status='blocked',reason='removed dangling arc outside final retained stroke bands')
            return deepcopy(rows),report
    g=graph(pieces)
    for q,owners in sorted(g.items()):
        if len(owners)==2:continue
        details={'point_mil':q,'degree':len(owners),'owners':[(identity(p),end) for p,end in owners]}
        if len(owners)==1:
            p,end=owners[0];other=[]
            for r in source:
                if identity(r)==identity(p):continue
                for re in ('start','end'):
                    distance=math.dist(q,r[re]);other.append({'source':identity(r),'end':re,'point_mil':r[re],
                        'distance_mm':distance*MM_PER_MIL,'max_join_mm':float(min(p['width'],r['width']))*MM_PER_MIL})
            details['all_other_primitive_endpoints']=sorted(other,key=lambda x:(x['distance_mm'],x['source'],x['end']))
            report['true_openings'].append(details)
        else:report['diagnostics'].append(dict(details,reason='branch'))
    if not closed or crossings:
        report.update(status='blocked',reason='outline is not a union of simple closed degree-two loops')
        return deepcopy(rows),report
    if not report['actions']:return deepcopy(rows),report
    originals={r[1]:r for r in rows if r and r[0]=='POLY' and len(r)>4 and r[4]==11}
    rectangles={uid for uid,r in originals.items() if r[6] and r[6][0]=='R'}
    if [p for p in sorted(source,key=identity) if p['source_id'] in rectangles] != [
            p for p in sorted(pieces,key=identity) if p['source_id'] in rectangles]:
        report.update(status='blocked',reason='rectangle_outline_would_require_geometric_modification')
        return deepcopy(rows),report
    replacements=[];used={r[1] for r in rows if len(r)>1 and isinstance(r[1],str)}
    for p in sorted(pieces,key=identity):
        if p['source_id'] in rectangles:
            if p['index']==0:
                replacements.append(deepcopy(originals[p['source_id']]))
            continue
        row=deepcopy(originals.get(p['source_id'],['POLY',p['source_id'],0,'',11,p['width'],[],0]))
        uid=p['source_id'] if p['index']==0 else p['source_id']+'__outline_'+str(p['index'])
        if uid in used and (p['source_id'] not in originals or p['index']!=0):
            report.update(status='blocked',reason='generated outline source ID collision');return deepcopy(rows),report
        used.add(uid);row[1]=uid
        row[6]=[*p['start'],'ARC',p['angle'],*p['end']] if p['kind']=='arc' else [*p['start'],'L',*p['end']]
        replacements.append(row)
    result=[];inserted=False
    for r in rows:
        if r and r[0]=='POLY' and len(r)>4 and r[4]==11:
            if not inserted:result.extend(replacements);inserted=True
        else:result.append(deepcopy(r))
    report.update(status='success',output_primitive_count=len(pieces))
    return result,report
