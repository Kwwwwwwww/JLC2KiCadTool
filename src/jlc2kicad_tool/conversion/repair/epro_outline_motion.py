"""Direction-preserving outline proposals, under the user's bounded A1 policy.

Source IDs order candidates but never determine which endpoint must remain fixed.
No project, reference, network or coordinate dispatch exists. Every proposal is
made on a copy and must preserve directions, source envelopes and intersections.
"""
from copy import deepcopy
from decimal import Decimal
import math
from uuid import NAMESPACE_URL, uuid5
from .epro_outline import (identity, graph, covered, validate, arc_geometry,
                           _line_angle, _projection, _parallel_eligibility, _open_ends)

MM = .0254
MAX_DIRECTION_DEG = .001
MAX_TRANSLATION_LINE_MM = 5


def angle(p):
    return math.degrees(math.atan2(float(p['end'][1]-p['start'][1]),float(p['end'][0]-p['start'][0])))


def direction_checks(source, candidate):
    new={identity(p):p for p in candidate};checks=[]
    for p in source:
        q=new.get(identity(p))
        if q is None:continue  # Deletions have their own full-curve coverage gate.
        c={'source':identity(p),'kind':p['kind']}
        if p['kind']=='line':
            old,new_angle=angle(p),angle(q);difference=abs((new_angle-old+180)%360-180)
            c.update(before_deg=old,after_deg=new_angle,change_deg=difference,
                     verified=p['start']!=p['end'] and q['start']!=q['end'] and difference<=MAX_DIRECTION_DEG)
        else:
            before=arc_geometry(p);after=arc_geometry(q)
            # Retained arc endpoints and sweep are exact, not tolerance-moved.
            exact=all(p[k]==q[k] for k in ('start','end','angle'))
            c.update(before_center_mil=before[0],after_center_mil=after[0],
                     before_radius_mil=before[1],after_radius_mil=after[1],verified=exact)
        checks.append(c)
    return checks


def _safe(source, candidate):
    return (all(c['verified'] for c in direction_checks(source,candidate))
            and all(covered(p,source) for p in candidate)
            and not validate(candidate)[1])


def _intersection(a,b):
    u=tuple(y-x for x,y in zip(a['start'],a['end']));v=tuple(y-x for x,y in zip(b['start'],b['end']))
    cross=lambda x,y:x[0]*y[1]-x[1]*y[0]
    denominator=cross(u,v)
    if not denominator:return None
    w=tuple(y-x for x,y in zip(a['start'],b['start']))
    t=cross(w,v)/denominator
    return tuple(x+t*d for x,d in zip(a['start'],u))


def _bridge(a,ae,b,be):
    start,end=a[ae],b[be]
    length=math.dist(start,end)
    if not 0<length<=float(min(a['width'],b['width'])):return None
    uid='outline_bridge_'+str(uuid5(NAMESPACE_URL,repr((identity(a),ae,identity(b),be,start,end))))
    return dict(source_id=uid,index=0,kind='line',start=start,end=end,width=min(a['width'],b['width']),angle=None)


def _action(method,a,ae,b,be):
    return dict(method=method,source_a=identity(a),end_a=ae,source_b=identity(b),end_b=be,
                old_point_mil=a[ae],baseline_old_endpoint_mil=b[be],envelope_verified=True)


def corner_candidate(pieces,a,ae,b,be,source):
    if a['kind']!='line' or b['kind']!='line' or _line_angle(a,b)<1:return None
    q=_intersection(a,b)
    if q is None or max(math.dist(q,a[ae]),math.dist(q,b[be]))>float(min(a['width'],b['width'])):return None
    candidate=deepcopy(pieces);ix={identity(p):p for p in candidate}
    ix[identity(a)][ae]=q;ix[identity(b)][be]=q
    if not _safe(source,candidate):return None
    action=_action('corner_extension',a,ae,b,be)
    action.update(new_point_mil=q,baseline_new_endpoint_mil=q,
                  endpoint_distances_mm=[math.dist(q,a[ae])*MM,math.dist(q,b[be])*MM],trimmed_length_mm=0,bridge_length_mm=0)
    return candidate,action


def bridge_candidate(pieces,a,ae,b,be,source):
    p=_bridge(a,ae,b,be)
    if p is None:return None
    candidate=deepcopy(pieces)+[p]
    if not _safe(source,candidate):return None
    action=_action('bridge',a,ae,b,be)
    action.update(new_point_mil=a[ae],baseline_new_endpoint_mil=b[be],
                  bridge_start_mil=p['start'],bridge_end_mil=p['end'],
                  bridge_length_mm=math.dist(p['start'],p['end'])*MM,trimmed_length_mm=0)
    return candidate,action


def parallel_candidate(pieces,a,ae,b,be,source):
    eligible=_parallel_eligibility(a,ae,b)
    if eligible is None:return None
    t,q=eligible['t'],eligible['projected']
    remaining=1-t if be=='start' else t
    if remaining<=0 or b[be]==q:return None
    candidate=deepcopy(pieces);ix={identity(p):p for p in candidate};ca,cb=ix[identity(a)],ix[identity(b)]
    cb[be]=q
    other='end' if ae=='start' else 'start';neighbors=graph(pieces)[a[other]]
    short=math.dist(a['start'],a['end'])*MM<=MAX_TRANSLATION_LINE_MM
    method='trim_and_bridge';translated=False
    if short:
        # Translate only when it makes genuinely collinear lines and the far
        # endpoint is free or is followed by one direction-preserving straight.
        adjacent=[p for p,end in neighbors if p is not a]
        if not adjacent or (len(neighbors)==2 and adjacent[0]['kind']=='line'):
            offset=tuple(y-x for x,y in zip(a[ae],q))
            trial=deepcopy(candidate);ti={identity(p):p for p in trial};ta=ti[identity(a)]
            ta['start']=tuple(x+d for x,d in zip(a['start'],offset));ta['end']=tuple(x+d for x,d in zip(a['end'],offset))
            collinear=max(_projection(ta[end],cb)[2]*MM for end in ('start','end'))<=1e-9
            if adjacent and collinear:
                old_neighbor=adjacent[0];neighbor=ti[identity(old_neighbor)];joint=_intersection(ta,neighbor)
                if joint is None:collinear=False
                else:
                    ne='start' if old_neighbor['start']==a[other] else 'end'
                    ta[other]=joint;neighbor[ne]=joint
            if collinear and all(c['verified'] for c in direction_checks(source,trial)):
                candidate=trial;ix=ti;ca,cb=ix[identity(a)],ix[identity(b)]
                method='parallel_translation';translated=True
    else:
        ca[ae]=q
        if not all(c['verified'] for c in direction_checks(source,candidate)):return None
        method='parallel_small_projection';translated=True
    if not translated:
        # User explicitly authorized: keep A and its arc unchanged, shorten B
        # along its original direction and join by a bounded transverse bridge.
        bridge=_bridge(ca,ae,cb,be)
        if bridge is None:return None
        candidate.append(bridge)
    else:bridge=None
    owners=graph(pieces)[b[be]];removed=None
    if len(owners)!=1:
        adjacent=[p for p,end in owners if p is not b]
        if len(owners)!=2 or len(adjacent)!=1 or adjacent[0]['kind']!='arc':return None
        removed=adjacent[0];far='end' if removed['start']==b[be] else 'start'
        if len(graph(pieces)[removed[far]])!=1:return None
        candidate=[p for p in candidate if identity(p)!=identity(removed)]
        bands=[p for p in candidate if p['kind']=='line']
        if not covered(removed,bands) or not covered(removed,[p for p in source if p['kind']=='line']):return None
    if not _safe(source,candidate):return None
    action=_action(method,a,ae,b,be)
    action.update(new_point_mil=ca[ae],baseline_new_endpoint_mil=cb[be],
                  perpendicular_offset_mm=eligible['offset']*MM,
                  trimmed_length_mm=math.dist(b[be],cb[be])*MM,
                  bridge_length_mm=math.dist(bridge['start'],bridge['end'])*MM if bridge else 0)
    if bridge:action.update(bridge_start_mil=bridge['start'],bridge_end_mil=bridge['end'])
    if removed:
        action['deleted_dangling_arc']={'source':identity(removed),'start_mil':removed['start'],'end_mil':removed['end'],
            'angle_deg':removed['angle'],'envelope_verified':True,'source_line_envelope_verified':True,
            'basis':'whole arc covered by original and retained straight stroke bands; final graph gate required'}
    return candidate,action


def apply_direction_preserving(pieces,source,report):
    for phase in ('corner_extension','parallel','bridge'):
        while True:
            ends=_open_ends(pieces);proposal=None
            if phase=='parallel':
                for _,ae,a in ends:
                    for b in sorted(pieces,key=identity):
                        if a is b:continue
                        eligible=_parallel_eligibility(a,ae,b)
                        if eligible is None:continue
                        other='end' if ae=='start' else 'start'
                        be='start' if _projection(a[other],b)[0]<eligible['t'] else 'end'
                        proposal=parallel_candidate(pieces,a,ae,b,be,source)
                        if proposal:break
                        report['projection_diagnostics'].append(dict(source_a=identity(a),source_b=identity(b),reason='direction_envelope_connectivity_or_bridge_guard_rejected'))
                    if proposal:break
            else:
                for i,(_,ae,a) in enumerate(ends):
                    for _,be,b in ends[i+1:]:
                        if a is b:continue
                        proposal=(corner_candidate if phase=='corner_extension' else bridge_candidate)(pieces,a,ae,b,be,source)
                        if proposal:break
                    if proposal:break
            if not proposal:break
            pieces,action=proposal;report['actions'].append(action)
    return pieces


def modification_inventory(source,candidate):
    old={identity(p):p for p in source};new={identity(p):p for p in candidate};changes=[]
    for uid in sorted(set(old)|set(new)):
        a,b=old.get(uid),new.get(uid)
        if a==b:continue
        if a is None:
            distance=math.dist(b['start'],b['end'])*MM;method='added_line';width=float(b['width'])*MM
        elif b is None:
            distance=0;method='covered_deletion';width=float(a['width'])*MM
        else:
            distance=sum(math.dist(a[e],b[e])*MM for e in ('start','end'));method='endpoint_motion';width=float(a['width'])*MM
            # Whole-line translation is one movement, not two independent moves.
            if a['kind']=='line' and tuple(y-x for x,y in zip(a['start'],b['start']))==tuple(y-x for x,y in zip(a['end'],b['end'])):
                distance/=2;method='translation'
        changes.append(dict(source=uid,method=method,before=a,after=b,
                            budget_distance_mm=distance,width_mm=width,theoretical_xor_increment_mm2=distance*width))
    return changes
