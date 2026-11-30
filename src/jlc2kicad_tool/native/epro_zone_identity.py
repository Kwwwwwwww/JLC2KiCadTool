"""Source-backed identity for native zones, and explicit temporary FILL ordering.

Identity is not a claim that a native FILL bounding-box zone is semantically
correct. The native importer caches its original filled vertices; those are
used BEFORE the first refill. Unknown/ambiguous matches fail closed.
"""
from collections import Counter
from hashlib import sha256
from math import hypot

from .check_determinism import canonical, key
from ..conversion.repair.epro_regions import endpoints, registration
from ..kicad.kicad_document import nodes, one, set_value, value, walk

# Verified native LayerToKi subset. Unlisted layers require a separate mapping.
LAYERS = {1:'F.Cu', 2:'B.Cu', 5:'F.Mask', 6:'B.Mask', 15:'In1.Cu', 16:'In2.Cu'}
# Native positions and rectangle centers/sizes each round to 500 nm. A corner
# computed from separately rounded center/size may accumulate two half steps.
IDENTITY_TOLERANCE_MM = .000501


def _vertices(zone, kind):
    return [obj[1:3] for polygon in nodes(zone, kind) for obj in walk(polygon)
            if str(obj[0]) in ('xy','start','end') and len(obj)==3]


def match_source_zones(rows, board, *, kinds=('FILL', 'POUR'), layer_map=None, renames=None):
    report={'status':'success','matched':[],'diagnostics':[],
            'basis':'KiCad 10.0.6 ParseContour / FILL cached filled polygon / POUR outline',
            'identity_tolerance_mm':IDENTITY_TOLERANCE_MM}
    try:
        shift=registration(rows,board)
    except ValueError as exc:
        report.update(status='error',diagnostics=[{'reason':str(exc)}]);return report
    zones=nodes(board,'zone')
    layer_map = LAYERS if layer_map is None else layer_map
    renames = renames or {}
    for source_index,row in enumerate(rows):
        if row[0] not in kinds:continue
        detail={'source_kind':row[0],'source_id':row[1],'source_index':source_index}
        try:
            layer=layer_map[row[4]]
            paths=row[7] if row[0]=='FILL' else row[8]
            if paths and not isinstance(paths[0],list):paths=[paths]
            pts=[(x*.0254+shift[0],-y*.0254+shift[1]) for p in paths for x,y in endpoints(p)]
            if not pts:raise ValueError('missing_source_contour')
            matches=[]
            for target_index,zone in enumerate(zones):
                if value(zone,'layer')!=layer or str(value(zone,'net'))!=renames.get(row[3],row[3]) or one(zone,'keepout') or one(zone,'attr'):
                    continue
                target=_vertices(zone,'filled_polygon' if row[0]=='FILL' else 'polygon')
                if not target:continue
                residual=max(min(max(abs(p[i]-q[i]) for i in (0,1)) for q in target) for p in pts)
                if residual<=IDENTITY_TOLERANCE_MM:matches.append((target_index,residual))
            if len(matches)!=1:raise ValueError('source_zone_identity_not_unique:'+str(len(matches)))
            target_index,residual=matches[0];zone=zones[target_index]
            priority=int(value(zone,'priority',0))
            detail.update(target_index=target_index,target_uuid=str(value(zone,'uuid')),layer=layer,
                          net=row[3],native_priority=priority,max_vertex_residual_mm=residual,
                          target_fingerprint=sha256(key(canonical(zone)).encode()).hexdigest())
            if row[0]=='POUR':
                order=row[7]
                if not isinstance(order,int) or isinstance(order,bool) or not 0<=order<=500:
                    raise ValueError('unsupported_source_fill_order')
                if priority!=500-order:raise ValueError('native_pour_priority_disagrees_with_source')
                detail['source_fill_order']=order
            report['matched'].append(detail)
        except (ValueError,KeyError,IndexError,TypeError) as exc:
            report['diagnostics'].append(dict(detail,reason=str(exc)));report['status']='error'
    counts=Counter(x['target_index'] for x in report['matched'])
    if any(n>1 for n in counts.values()):
        report['status']='error';report['diagnostics'].append({'reason':'multiple_source_records_share_target'})
    return report


def _bounds(zone):
    points=list(_vertices(zone,'polygon'))
    for polygon in nodes(zone,'polygon'):
        for arc in [x for x in walk(polygon) if str(x[0])=='arc']:
            a,b,c=(one(arc,k)[1:3] for k in ('start','mid','end'))
            ax,ay=a;bx,by=b;cx,cy=c
            div=2*(ax*(by-cy)+bx*(cy-ay)+cx*(ay-by))
            if abs(div)<1e-18:raise ValueError('degenerate_zone_arc')
            aa=ax*ax+ay*ay;bb=bx*bx+by*by;cc=cx*cx+cy*cy
            x=(aa*(by-cy)+bb*(cy-ay)+cc*(ay-by))/div
            y=(aa*(cx-bx)+bb*(ax-cx)+cc*(bx-ax))/div
            radius=hypot(ax-x,ay-y)
            # Full circle bounds deliberately overapproximate the arc. A
            # potential same-priority overlap is rejected, never guessed safe.
            points.extend(((x-radius,y-radius),(x+radius,y+radius)))
    if not points:raise ValueError('missing_zone_outline')
    return (min(p[0] for p in points),min(p[1] for p in points),max(p[0] for p in points),max(p[1] for p in points))


def plan_priorities(rows, board, matches):
    report={'status':matches['status'],'actions':[],'diagnostics':[],
            'source_semantics':'FILL priority ordering is a determinism policy, NOT verified source priority semantics',
            'policy':'Preserve POUR 500-fillOrder. Copper FILLs use increasing unused priorities in source record order, above native 500 and below the next reserved band. Mask FILL and native teardrops are unchanged.'}
    if matches['status']!='success':
        report['diagnostics']=matches['diagnostics'];return report
    zones=nodes(board,'zone')
    fills=[m for m in matches['matched'] if m['source_kind']=='FILL' and m['layer'].endswith('.Cu')]
    fill_indices={m['target_index'] for m in fills}
    reserved={int(value(z,'priority',0)) for i,z in enumerate(zones) if i not in fill_indices}
    # The native FILL band is 500, native source POURs are <=500, and native
    # teardrops use 600. Keep the latter band intact; never overwrite priorities
    # to accommodate unsupported inputs. This is explicitly temporary ordering
    # of refillable FILL approximations, authorized for determinism evaluation.
    ceiling=min((p for p in reserved if p>500),default=2**31-1)
    candidate=501
    for m in sorted(fills,key=lambda x:x['source_index']):
        if m['native_priority']!=500:
            report['diagnostics'].append({'source_id':m['source_id'],'reason':'unexpected_native_fill_priority'})
            continue
        while candidate in reserved:candidate+=1
        if candidate>=ceiling:
            report['diagnostics'].append({'reason':'insufficient_free_fill_priority_band'});break
        report['actions'].append(dict(m,before=m['native_priority'],after=candidate))
        candidate+=1
    pours=[m for m in matches['matched'] if m['source_kind']=='POUR']
    for i,a in enumerate(pours):
        for b in pours[i+1:]:
            if a['layer']!=b['layer'] or a['native_priority']!=b['native_priority']:continue
            try:
                x,y=_bounds(zones[a['target_index']]),_bounds(zones[b['target_index']])
                if min(x[2],y[2])>max(x[0],y[0]) and min(x[3],y[3])>max(x[1],y[1]):
                    report['diagnostics'].append({'reason':'same_priority_pour_overlap_requires_source_rule',
                                                  'source_ids':[a['source_id'],b['source_id']]})
            except (ValueError,TypeError) as exc:
                report['diagnostics'].append({'reason':str(exc),'source_ids':[a['source_id'],b['source_id']]})
    if report['diagnostics']:report.update(status='error',actions=[])
    return report


def apply_priorities(board, plan):
    if plan['status']!='success':raise ValueError('Unverified priority plan')
    zones=nodes(board,'zone')
    # Check every precondition before the first mutation.
    for action in plan['actions']:
        z=zones[action['target_index']]
        if (int(value(z,'priority',0))!=action['before'] or
                str(value(z,'uuid'))!=action['target_uuid'] or
                sha256(key(canonical(z)).encode()).hexdigest()!=action['target_fingerprint']):
            raise ValueError('Stale zone priority plan')
    for action in plan['actions']:set_value(zones[action['target_index']],'priority',action['after'])
