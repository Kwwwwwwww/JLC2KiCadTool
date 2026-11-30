"""Whole source rectangular-slot scopes without altering routed contours.

Native empty rectangles become individual edges during DRC. Preserve the four
source edges and their source whole-object region classification, and detect
edits that invalidate that classification instead of silently guessing it.
"""
from collections import Counter
from decimal import Decimal
from math import isfinite

from ..pcb.epro2_geometry import mil,pcb_xy,primitives
from ...kicad.kicad_document import S,nodes,one,value
from ...source.epro2_design import uid
from .epro2_map import both,quoted
from .epro2_pad_edges import edge_window,native_edge_stroke_nm
from .epro2_region_scope import rectangle,_point
from .epro2_slots import EDITOR,circle_point,slot_regions
from .epro2_via_scope import VIA_SCOPE,normal_via_scope


def source_contains(source_region,points):
    path=source_region.data['path'][0]
    if path[0]=='R':
        _,x,y,w,h,_,_=path
        return all(x<=px<=x+w and y-h<=py<=y for px,py in points)
    if path[0]=='CIRCLE':
        _,x,y,r=path
        return all((px-x)**2+(py-y)**2<=r*r for px,py in points)
    raise ValueError('unverified region shape')


def fixed_edge_expression(shape):
    start,end=one(shape,'start')[1:3],one(shape,'end')[1:3]
    def ends(a,b):
        return ' && '.join(f'A.{key}_{axis} == {number:.6f}mm'
                          for key,point in (('Start',a),('End',b)) for axis,number in zip(('X','Y'),point))
    # Stock 10.0.6 normalizes zero-width unfilled lines to its 0.10 mm
    # DEFAULT_LINE_WIDTH while loading. Keep the source file unchanged and
    # validate the actual loaded representation used by the DRC engine.
    width=native_edge_stroke_nm(shape)/1e6
    return (f"A.Type == 'Graphic' && A.Shape == 'Segment' && A.Layer == 'Edge.Cuts'"
            f" && A.Line_Width == {width:.6f}mm && (({ends(start,end)}) || ({ends(end,start)}))")


def apply_rect_slot_clearances(plan,board,document,model,areas,editor_version,land_policy,offset):
    report={'written':[],'blocked':[],'source_vias':0,'slots':[],
            'evidence_level':'SOURCE_SEMANTICS_VERIFIED',
            'basis':'3.2.149 SOLID multilayer FILL Slot Region; SAFE [8,5]/[12,8]; whole source control-point membership',
            'limitations':'unrotated rectangular source machining slots, verified normal vias; boundary edits require regenerated scope mapping'}
    if editor_version!=EDITOR:return report
    source_slots=[r for r in document.records if r.kind=='FILL' and r.data.get('layerId')==12
                  and r.data.get('path') and r.data['path'][0][0]=='R']
    if not source_slots:return report
    def fail(reason):report['blocked'].append(reason);return report
    default=next((r for r in model.rules if r.kind=='SAFE' and r.default),None)
    if (not default or default.context.isForAll!='ALL' or not default.context.safeSpacing[0].isOpen
            or any('SAFE' in s.ruleKeyValue and s.target_type not in ('REGION','POUR') for s in model.selectors)):
        return fail('unverified ordinary SAFE selector or layer table for rectangular slots')
    resolved=slot_regions(document,model,areas,default,report)
    if resolved is None:return report
    regions,rejected=resolved;choices=[(None,default,default.context.safeSpacing[0]),*regions]
    cells=((8,5),(12,8))
    if any(edge_window(row.content[i][j]) is None for _,_,row in choices for i,j in cells):
        return fail('unsupported rectangular-slot copper/drill value')
    valid,via_group,blocked=normal_via_scope(board,document,land_policy,allow_existing=True)
    report['blocked'].extend(blocked)
    if not valid:return report
    source_regions={r.identifier:r for r in document.records if r.kind=='REGION'}
    source_counts=Counter(r.identifier for r in source_slots)
    native=nodes(board,'gr_line');counts=Counter(value(n,'uuid') for n in native)
    targets={value(n,'uuid'):n for n in native if counts[value(n,'uuid')]==1}
    groups=nodes(board,'group');claimed={str(m) for g in groups for m in (one(g,'members') or [])[1:]}
    pending=[]
    def via(side):return f"({side}.Type == 'Via' && {side}.Via_Type == 'Through' && {side}.memberOfGroup({quoted(VIA_SCOPE)}))"
    def inside(area,side):
        point=(circle_point(area,f'{side}.Position_X',f'{side}.Position_Y') if 'source_circle_mm' in area
               else _point(area,side,'Position_'))
        return f'({via(side)} && {point})'
    def pair_in(area):return f"({inside(area,'A')} || {inside(area,'B')})"
    known=' || '.join(pair_in(a) for a,_,_ in regions) or '0'
    unknown=' && '.join(f"({side}.Type != 'Via' || !{side}.intersectsArea({quoted(a['name'])}))"
                       for a in rejected for side in ('A','B')) or '1'
    for number,source in enumerate(source_slots,1):
        data=source.data
        try:
            if (source_counts[source.identifier]!=1 or not rectangle(source) or data.get('groupId')!=0
                    or data.get('netName')!='' or data.get('fillStyle')!='SOLID' or data.get('isBridgingCopper') is not False):
                raise ValueError('unverified rectangular source machining contour')
            width=mil(data['width'])
            if not isfinite(width) or width<0:raise ValueError('invalid source machining contour width')
            parts=list(primitives(data['path'][0],close=True));shapes=[];points=[p[1] for p in parts]
            identity=uid(document.uuid,'FILL',source.identifier)
            for index,(kind,a,b,_) in enumerate(parts):
                key=uid(identity,index);shape=targets.get(key)
                if (kind!='line' or shape is None or key in claimed or value(shape,'layer')!='Edge.Cuts'
                        or tuple(one(shape,'start')[1:3])!=pcb_xy(a,offset)
                        or tuple(one(shape,'end')[1:3])!=pcb_xy(b,offset)
                        or value(one(shape,'stroke'),'width')!=width):
                    raise ValueError('source slot edges are missing, changed, duplicated or already grouped')
                shapes.append(shape)
            native_points=[pcb_xy(p,offset) for p in points]
            bounds=[min(p[i] for p in native_points) for i in (0,1)]+[max(p[i] for p in native_points) for i in (0,1)]
            if any(all(bounds[i]<=a['bounds_mm'][i+2] and a['bounds_mm'][i]<=bounds[i+2] for i in (0,1)) for a in rejected):
                raise ValueError('whole rectangular source slot touches an unverified region')
            static=[entry for entry in regions if source_contains(source_regions[entry[0]['source_id']],points)]
            # Native line/hole collision includes the line's half stroke. The
            # source machining contour is its path. Rounding outward by at
            # most one target IU avoids a falsely permissive half-IU bound.
            native_stroke_nm=native_edge_stroke_nm(shapes[0])
            half_stroke=native_stroke_nm//2
            if any(0<edge_window(row.content[12][8])['source_cutoff_nm']<=half_stroke for _,_,row in choices):
                raise ValueError('positive source hole limit is not representable with the existing stroke')
            group_name=f'EPRO2 source rectangular slot {number}'
            if any(str(g[1]).casefold()==group_name.casefold() for g in groups):
                raise ValueError('rectangular source slot group name conflicts')
        except (KeyError,TypeError,ValueError,IndexError) as error:
            report['blocked'].append(f'{source.identifier}: {error}');continue
        edge_groups=[]
        for index,shape in enumerate(shapes,1):
            edge_name=f'{group_name} boundary {index}'
            if any(str(g[1]).casefold()==edge_name.casefold() for g in groups):
                report['blocked'].append(f'{source.identifier}: rectangular edge group name conflicts');break
            edge_groups.append([S('group'),edge_name,[S('uuid'),uid(identity,'rectangular slot boundary',index)],
                                [S('members'),value(shape,'uuid')]])
        if len(edge_groups)!=4:continue
        for index,(shape,edge_group) in enumerate(zip(shapes,edge_groups),1):
            item=plan.emit(default,'FILL.path / target scope validity',data['path'],f'rectangular slot {number} boundary {index}',
                'assertion',{'expression':fixed_edge_expression(shape)},f"A.memberOfGroup({quoted(edge_group[1])})",
                evidence='target expression guard for compiled whole-source-slot membership',scope=group_name)
            item.update(status='TARGET_MAPPING_GUARD',rect_slot_geometry_guard={'source_id':source.identifier,'edge':index},
                        source_object_kind='FILL',source_object_line=getattr(source,'line',None))
            report['written'].append(item['name'])
        def edge(side):return f"({side}.Type == 'Graphic' && {side}.Shape == 'Segment' && {side}.Layer == 'Edge.Cuts' && {side}.memberOfGroup({quoted(group_name)}))"
        guard=f'({both(edge,via)}) && ({unknown})'
        for constraint,cell in (('edge_clearance',(8,5)),('physical_hole_clearance',(12,8))):
            def limit(entry):return entry[2].content[cell[0]][cell[1]]
            baseline=max(static,key=limit) if static else choices[0]
            selections=[(None,baseline,f'!({known})')]
            selections += [(a,max([*static,(a,r,row)],key=limit),pair_in(a)) for a,r,row in regions]
            for scope,selected,membership in selections:
                _,rule,row=selected;source_value=limit(selected);window=edge_window(source_value)
                minimum=(window['native_min_nm'] if constraint=='edge_clearance' else
                         window['source_cutoff_nm']-half_stroke if window['source_cutoff_nm'] else 0)
                item=plan.emit(rule,f'safeSpacing[layerId={row.layerId}].content[{cell[0]}][{cell[1]}]',source_value,
                    f'rectangular slot {number} {constraint}',constraint,{'min':str(Decimal(minimum).scaleb(-6))},
                    f'({guard}) && ({membership})',scope=scope['name'] if scope else 'outside via regions',evidence=report['basis'])
                item.update(cell=list(cell),source_mil=source_value,source_types=['Slot region','Via' if constraint=='edge_clearance' else 'Drill'],
                    source_scope=scope['name'] if scope else 'outside via regions',
                    rect_slot_mapping={'source_id':source.identifier,'slot_group':group_name,'number':number,
                        'whole_slot_regions':[a['name'] for a,_,_ in static],
                        'independent_drill_check':constraint=='physical_hole_clearance','source_comparison':window,
                        'native_stroke_compensation_nm':half_stroke if constraint=='physical_hole_clearance' else 0,
                        'source_stroke_nm':round(width*1e6),'native_loaded_stroke_nm':native_stroke_nm,
                        'target_rounding_bound_nm':1,'native_min_nm':minimum})
                report['written'].append(item['name'])
        pending.extend(edge_groups)
        pending.append([S('group'),group_name,[S('uuid'),uid(identity,'rectangular slot scope')],
                        [S('members'),*[value(g,'uuid') for g in edge_groups]]])
        report['slots'].append({'source_id':source.identifier,'group':group_name,'edge_ids':[value(s,'uuid') for s in shapes],
                                'whole_slot_regions':[a['name'] for a,_,_ in static],'source_bounds_mm':bounds})
    if report['written']:
        board.extend(pending)
        if via_group:board.append(via_group)
        report['source_vias']=len(valid)
    return report
