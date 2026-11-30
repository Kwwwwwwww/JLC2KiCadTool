"""Preserve both source copper/slot and drill/slot limits for circular vias."""
from collections import defaultdict
from decimal import Decimal,ROUND_CEILING

from ...kicad.kicad_document import nodes
from .epro2_map import both,quoted
from .epro2_region_scope import _point,straight_via_distance_window
from .epro2_slots import EDITOR,SLOT_SCOPE,circle_in_area,circle_point,slot_regions

from .epro2_via_scope import VIA_SCOPE,normal_via_scope


def apply_via_slot_clearances(plan,board,document,model,areas,editor_version,land_policy, *, trace=None):
    report={'written':[],'blocked':[],'source_vias':0,'size_classes':[],
            'evidence_level':'SOURCE_SEMANTICS_VERIFIED',
            'basis':'SAFE [8,5] and [12,8]; concentric circular land/hole distance identity'}
    def fail(reason):
        report['blocked'].append(reason);return report
    if editor_version!=EDITOR:return report
    parents=[board,*nodes(board,'footprint')]
    if not any(g[1]==SLOT_SCOPE for p in parents for g in nodes(p,'group')):return report
    default=next((r for r in model.rules if r.kind=='SAFE' and r.default),None)
    if (not default or default.context.isForAll!='ALL' or not default.context.safeSpacing[0].isOpen
            or any('SAFE' in s.ruleKeyValue and s.target_type not in ('REGION','POUR') for s in model.selectors)):
        return fail('unverified ordinary SAFE selection for via/slot coupling')
    resolved=slot_regions(document,model,areas,default,report)
    if resolved is None:return report
    regions,rejected=resolved
    choices=[(None,default,default.context.safeSpacing[0]),*regions]
    for _,rule,row in choices:
        if any(straight_via_distance_window(row.content[i][j]) is None for i,j in ((8,5),(12,8))):
            return fail('nonpositive or unsupported source copper/drill slot limits')
    valid,scope_group,blocked=normal_via_scope(board,document,land_policy)
    report['blocked'].extend(blocked)
    if not valid:return report
    by_size=defaultdict(list)
    for key,size in valid.items():by_size[size].append(key)
    def slot(side):return f"({side}.Type == 'Graphic' && {side}.Shape == 'Circle' && {side}.memberOfGroup({quoted(SLOT_SCOPE)}))"
    def inside(area,side):
        point=(circle_point(area,f'{side}.Position_X',f'{side}.Position_Y') if 'source_circle_mm' in area
               else _point(area,side,'Position_'))
        return f"({circle_in_area(area,side)} || ({side}.Type == 'Via' && {point}))"
    known=' || '.join(inside(a,side) for a,_,_ in regions for side in ('A','B')) or '0'
    unknown=' && '.join(f"!{side}.intersectsArea({quoted(a['name'])})" for a in rejected for side in ('A','B')) or '1'
    for number,(outer,hole) in enumerate(sorted(by_size),1):
        if trace is not None:
            trace[outer, hole] = tuple(sorted(by_size[outer, hole]))
        # Native copper SHAPE_CIRCLE truncates diameter / 2 to integer IU.
        # Keep the nominal circular drill radius, including a half IU, and
        # round the resulting written bound outward rather than dropping it.
        copper_radius=outer//2
        annulus=Decimal(copper_radius)-Decimal(hole)/2
        def via(side):
            return (f"({side}.Type == 'Via' && {side}.Via_Type == 'Through' && {side}.memberOfGroup({quoted(VIA_SCOPE)})"
                    f" && {side}.Diameter == {outer/1e6:.6f}mm && {side}.Hole == {hole/1e6:.6f}mm)")
        def coupled(row):
            c=straight_via_distance_window(row.content[8][5]);h=straight_via_distance_window(row.content[12][8])
            c_bound=Decimal(c['native_min_nm'])+Decimal(outer)/2-copper_radius
            h_bound=Decimal(h['native_min_nm'])-annulus
            minimum=int(max(c_bound,h_bound).to_integral_value(rounding=ROUND_CEILING))
            return minimum,c,h
        # Greatest regional result wins, independently preserving both families.
        ordered=[choices[0],*sorted(choices[1:],key=lambda x:(coupled(x[2])[0],x[0]['name']))]
        for area,rule,row in ordered:
            minimum,c,h=coupled(row)
            membership=f"({inside(area,'A')} || {inside(area,'B')})" if area else f'!({known})'
            source={'copper_slot_mil':row.content[8][5],'drill_slot_mil':row.content[12][8]}
            item=plan.emit(rule,f'safeSpacing[layerId={row.layerId}].content[8][5]+[12][8]',source,
                           f'coupled via slot class {number}','edge_clearance',{'min':str(Decimal(minimum).scaleb(-6))},
                           f'({both(slot,via)}) && ({unknown}) && ({membership})',
                           scope=area['name'] if area else 'source default',evidence=report['basis'])
            item.update(cell=[8,5],source_types=['Slot region','Via'],source_scope=area['name'] if area else 'source default',
                        via_slot_coupling={'source_values':source,'copper_comparison':c,'drill_comparison':h,
                                           'outer_nm':outer,'hole_nm':hole,'annulus_nm':float(annulus),
                                           'native_copper_radius_nm':copper_radius,
                                           'half_iu_bound_rounding':'outward ceil; at most 1 nm',
                                           'native_min_nm':minimum,'formula':'max(C_native, H_native - annulus)',
                                           'size_class':number,'source_count':len(by_size[outer,hole])})
            report['written'].append(item['name'])
        report['size_classes'].append({'number':number,'outer_nm':outer,'hole_nm':hole,'count':len(by_size[outer,hole])})
    board.append(scope_group)
    report['source_vias']=len(valid)
    return report
